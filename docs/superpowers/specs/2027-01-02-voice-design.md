# Phase C, step 7: Voice

**Status:** built in 0.25.0. [Trial results](#trial-results) · [As built](#as-built)

## Goal

Alfred answers when you speak to him, ignores the door, the keyboard and the radio as far as he can, and uses the keys you choose.

---

## Today

**Noticing speech.** Alfred measures loudness. Anything louder than the room counts as speech and goes to Whisper, which turns it into words.

I ran 36 made-up noises (typing, a door, a fan, short bursts, beeps, music) through today's code and the Whisper model already on this Mac. **All 36 came back as words**, such as "Thank you." and "We'll be right back."

- **Waiting for his name:** the words are thrown away unless they start with the wake word. None did. It still costs a Whisper run each time.
- **Just after a reply, or after the listen key:** no wake word is needed, so those words become a request.
- **Waiting for a yes or no:** none of the 36 counted as a yes. But "okay", "sure" and "yeah" do count for everyday approvals, so noise turned into one of those would approve something.

These are computer-made sounds, so they show the fault exists, not how often it happens in a real room.

**The wake word.** Alfred accepts any first word within two letters of "alfred", "alfrad" or "alfredo". In the Mac's own word list of English, 34 words pass, including *afraid*, *alarmed*, *allied*, *Fred*, *Wilfred* and *Manfred*. "Afraid so." wakes him. "Okay, Alfred" and "Good morning, Alfred" do not, because only "hey" may come first.

**Hotkeys.** Option+Space (listen) and Control+Option+Q (emergency stop) are fixed in the code. If macOS refuses one, only a log file says so. If another app uses the same keys, macOS may accept both, and nothing tells Alfred.

---

## What you would see

In **Settings → Voice**:

- **Wake word sensitivity:** Strict, Normal or Relaxed.
- **Ignore sounds that aren't speech:** on. Turning it off brings back today's behaviour.

In a new **Settings → Hotkeys**:

- **Listen:** choose **Change**, then press the keys you want. It can also be turned off.
- **Emergency stop:** can be changed, never turned off.
- **Every new choice is tried first.** Alfred asks you to press the keys once more and saves them only when they reach him. If they don't within 10 seconds, he keeps the old ones and says so.

Everywhere that names a hotkey shows yours.

---

## 1. Noticing speech

**Silero VAD 6.3**, a small model that answers one question about each 32 ms of sound: is this speech?

| | |
|---|---|
| Licence | MIT |
| Size | 1.25 MB (`silero_vad_16k_op15.onnx`) |
| Runs with | `onnxruntime`, already in Alfred for his voice |
| Where | On this Mac. No sound leaves it |
| Its makers' results | Correctly silent on 87% of everyday noise recordings. The older WebRTC detector: 0% |
| Its makers' warnings | Music with voice-like instruments, and very high voices |

- **Shipped inside the app**, with its checksum tested in the build. Nothing to download later.
- **Both must agree:** loud enough, and speech. Loudness alone stays as the fallback if the model can't start, and Settings says so.
- **At the end of each utterance**, one with too little speech in it is dropped before Whisper sees it.
- **The start isn't cut off:** the sound just before speech is kept, as now.
- **Interrupting him:** the same test applies, so a dropped pan no longer stops him mid-sentence. His own voice is speech too, so removing his echo stays macOS's job.

**It cannot tell who is speaking.** A person on television is speech. Recognizing your voice alone would be a separate piece of work, and would mean keeping a voice print.

**Also compared in the trial:** Whisper reports its own guess that there was no speech. That needs no new model. If it does as well, I'd use it and leave Silero out.

## 2. The wake word

| Setting | Letters that may differ |
|---|---|
| Strict | 0 |
| Normal | 1 |
| Relaxed | 2, as today |

- **Your other spellings always count**, at every setting.
- **Short names are stricter.** A wake word of four letters or fewer allows at most one.
- **A few openings are accepted:** "hey", "hi", "hello", "okay", "ok" and "good morning".
- **Default: Normal**, if the trial shows it still hears the name. With Normal, one other word in the Mac's list passes: *Alfreda*. Otherwise Relaxed stays.

## 3. Hotkeys

- **The Mac shell owns them, as now,** and reads them from Alfred's settings file itself. The emergency stop must work when the rest of Alfred is stuck.
- **The new keys work before the old ones are released.** A failed change can't leave you without a stop.
- **If the saved keys can't be read or registered,** the standard ones are used and the window says so.
- **Refused:** keys without Control, Option or Command (function keys are fine); Option or Option+Shift with a letter, number or symbol, because those type characters; the same keys for both; and common Mac ones such as Command+Q, C, V, Space and Tab.
- **Only you can change them,** in Settings. Alfred's file tools already can't touch that file.

---

## The trial

**Made-up sound only. No microphone, and nobody is recorded.** It needs one download: the 1.25 MB model file, from Silero's 6.3 release on GitHub, kept outside the project.

**Sounds**
- **Speech:** about 20 short sentences in several of the Mac's voices and Alfred's own, loud and quiet, clean and with noise behind them. Includes "yes", "no" and "stop", the easiest to lose.
- **Not speech:** the kinds above, with more variety.
- **Names:** "Alfred" in each voice, with and without an opening, and sentences starting with words like "afraid" and "Fred".

**Compared:** today's loudness test, Whisper's own guess, Silero, and the last two together.

**To go ahead, the new test must:**
1. lose no speech that today's test keeps, "yes", "no" and "stop" included;
2. stop at least 9 in 10 of the noises that now become words;
3. cut off no first words;
4. take under 2 ms for each 32 ms of sound.

Normal becomes the default only if it hears the name as often as Relaxed does.

**What it can't show:** your room, microphone and voice. Computer voices are clearer than people. You'd be the first real test, which is why the switch exists.

---

## Trial results

Run on made-up sound only: 12 computer voices, 13 kinds of made-up noise and the Mac's own alert sounds.

| | Today | With Silero |
|---|---|---|
| Noises that reach Whisper, of 274 | 270 | 10 |
| Speech clips missed, of 3,888 | 41 | 0 |
| Noises that interrupt Alfred, of 260 | 177 | 5 |
| Times "stop" interrupts him, of 12 | 8 | 12 |

The last two rows include a shorter interruption time, explained below.

- **Noise can approve something today.** Of 75 noises given to Whisper, 4 came back as "Yeah." or "Okay.": typing, a door, a vacuum and footsteps. Alfred counts those as a yes for everyday approvals. Silero stopped all four. The first check, with 36 noises, had found none.
- **No speech was lost**, including "yes", "no" and "stop", quiet speech, and speech over a fan or typing. The 41 clips missed today were all over a fan; Silero heard them.
- **No first words were cut off.**
- **Words came out slightly better.** Of 120 sentences, the exact words came back for 102 with Silero and 96 today. Today's code sometimes put "Thank you." in front, made from the fan.
- **Time:** under 0.1 ms for almost every 32 ms piece, 0.3 ms at worst.
- **Music is the weak spot.** 7 of 20 made-up tunes still got through, and 3 of the Mac's alert sounds.
- **Whisper's own guess is no use here.** It said "speech" for all 75 noises. Silero is needed.

**The wake word**, 84 sentences that start with his name and 108 that don't:

| | Heard his name | Woke by mistake |
|---|---|---|
| Strict | 83 | 4 |
| Normal | 83 | 12 |
| Relaxed, as today | 83 | 83 |

- **Normal becomes the default.** All 12 of its mistakes were "All Fred wants is lunch".
- **The new openings matter:** without them, today's code heard only 47 of the 84.

**Decided from this**
- A sound counts as speech when it is loud enough and Silero is at least 50% sure. It goes on counting until Silero falls below 35%.
- Speech interrupts Alfred after 160 ms instead of 200. "Stop" is short, and 200 ms missed it in 4 voices of 12. Without Silero the time stays at 200.

**Not shown:** a real room, microphone or person, and Alfred's own voice coming back through the speakers.

---

## Risks

| Risk | Answer |
|---|---|
| Quiet or unusual voices are ignored | Tested quietly and in noise. The switch turns it off |
| A short "stop" is lost | Its own test. The emergency stop never depends on voice |
| A hotkey change leaves no stop | The new one must work before the old one goes |
| Microphone pieces aren't 32 ms long | They are joined and cut to size, and tested with uneven pieces |

## Left out

- Recognizing your voice alone.
- Hold to talk. The keys would allow it, so it could come later.
- A wake-word model that listens without Whisper.
- Choosing a language for Whisper. It guesses now, and some noises came back in Russian or German.

## Order

1. ✅ Trial, with the results added here.
2. ✅ Build as **0.25.0**: speech detection, the wake word setting and hotkeys, with tests and a short list to try.

## As built

Differences from the plan above:

- **Hotkeys have their own file,** `~/.alfred/hotkeys.json`, written only by the Mac shell. The emergency stop then depends on nothing else, and a fault in the settings file can't affect it. Alfred's file tools can't touch it either.
- **The rule for keys is simpler:** two of Control, Option and Command with another key, Option+Space, or a function key. A short list of combinations macOS uses is refused.
- **"Listen for: Speech only or Any loud sound"** is a choice instead of a switch.
- **"Good afternoon" and "good evening"** may also come before his name.
- **Hotkey changes apply at once,** without the Save button.

The detector is in `sidecar/alfred/voice/speech.py`, with the model and its licence beside it. The hotkeys are in `apps/desktop/src-tauri/src/hotkeys.rs`.
