# Voipy

A small Baresip softphone for the native Noctalia Shell (tested against Noctalia 5.6.0 and Baresip 4.6.0). The phone icon opens a panel with three tabs:

- **Dialer:** Type a number, extension, or SIP address (`sip:alice@example.org`), or use the keypad. Answer, decline, or hang up calls; mute the microphone and send keypad tones during a connected call.
- **Recents:** See the last 30 ended calls, load just the phone number or numeric extension (without `sip:` or the server) into the dialer, or clear the history.
- **Account:** Configure one SIP account with a username, server (optional port), password, optional authentication username, and UDP, TCP, or TLS transport.

## Install

You need native Noctalia with plugin API 43 (not the legacy Quickshell/QML shell), Baresip with `ctrl_dbus` and `pulse` modules, PulseAudio or `pipewire-pulse`, Python 3 with PyGObject (`gi`), and `dbus-daemon`. Voipy uses the default system microphone and speakers and offers G.711 (PCMU/PCMA).

From the project directory:

```sh
plugins="${XDG_DATA_HOME:-$HOME/.local/share}/noctalia/plugins"
mkdir -p "$plugins"
cp -r voipy "$plugins/"
noctalia msg config-reload
noctalia msg plugins enable voipy/voipy
```

Once the plugin is enabled (the command may finish in the background), use **Add Widget** in Noctalia’s bar settings and choose **Voipy**. You can also open the panel without adding it to a bar:

```sh
noctalia msg panel-toggle voipy/voipy:phone-panel
```

Enter your provider’s details under **Account**, choose **Save & connect**, and wait for **Registered** before dialing. A blank password keeps the existing one when the SIP username and server are unchanged. TLS protects SIP signaling when supported by the server; Voipy does not configure encrypted call media.

## Record a call

Recording is optional. Before installing, build the module with a C compiler, `pkg-config`, libsndfile development files, and Baresip and libre development files matching your installed Baresip (tested with 4.6.0):

```sh
cc -std=c11 -O2 -Wall -Wextra -Werror -shared -fPIC -pthread \
  $(pkg-config --cflags libbaresip libre sndfile) \
  -o voipy/voipy_record.so voipy/voipy_record.c \
  $(pkg-config --libs libbaresip libre sndfile)
```

Install as above, including the built `voipy_record.so`, and reload the plugin when no call is active. Rebuild the module if you upgrade Baresip or libre. Calls work without the module, but recording does not.

Once connected, press **Record call** in the Dialer. Press **Stop recording** to save without hanging up, or end the call to save automatically. Each take goes into a separate private folder under `~/Downloads/voipy-recordings` (or your configured XDG Downloads folder). The folder and both WAV filenames include the local recording start date and time and the other party’s phone number (or `unknown-number` for nonnumeric SIP addresses). For example, `2026-12-06_11-23-45_+12025550142_abcd1234/` contains files ending in `_local.wav` (outgoing audio) and `_remote.wav` (incoming audio). The final suffix keeps takes unique. Existing recordings with `local.wav` and `remote.wav` still work. No audio is recorded before you press **Record call**. Get any required consent before recording.

## Transcribe a recording

Open **Text**, find a finished recording, and press **Whisper Small**. Transcription runs in the background, on your machine, and saves `transcript.txt` next to the WAVs. The transcript separates **You** from **Other caller** and includes track-relative timestamps for the local backend. Re-running transcription replaces the previous text only if the new run succeeds. The latest 20 recordings are listed; nothing runs automatically. Use **Show text** to expand an inline preview or **Open transcript** to read the full file in your default text editor.

For local transcription install `whisper-cli` from whisper.cpp and `ffmpeg` (on Arch/CachyOS: `sudo pacman -S whisper-cpp ffmpeg`). Download the multilingual Whisper Small model (about 488 MB):

```sh
models="${XDG_DATA_HOME:-$HOME/.local/share}/whisper.cpp/models"
mkdir -p "$models"
curl -fL https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin \
  -o "$models/ggml-small.bin.part" && mv "$models/ggml-small.bin.part" "$models/ggml-small.bin"
```

To use a service instead, install `curl` and save an **API base URL** such as `https://api.openai.com/v1`, the service’s audio transcription model (default `whisper-1`), and an API key if required. The server must support multipart `POST /audio/transcriptions` relative to the base URL and return JSON with a `text` field. HTTPS is required except for localhost. **Use API… → Upload & transcribe** sends each available audio track to that server separately; check consent, provider retention, upload limits, and possible charges first. API output is plain text per speaker, without timestamps. The optional key is stored in an owner-only file, not a keyring; changing the URL does not reuse an old key.

## Open `tel:` links

To make Voipy the default handler for phone links, install the desktop entry as your user:

```sh
applications="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$applications"
install -m 644 voipy-tel.desktop "$applications/voipy-tel.desktop"
xdg-mime default voipy-tel.desktop x-scheme-handler/tel
```

Clicking a `tel:` link fills the dialer without calling automatically. Basic numbers such as `tel:+1-202-555-0142` are supported; links with parameters such as `;ext=` or `;phone-context=` require manual entry. To switch back, run `xdg-mime default <previous-app.desktop> x-scheme-handler/tel` with the previous handler’s desktop ID.

## Panel placement and keyboard shortcut

Right-click the Voipy bar icon, or go to **Settings → Plugins → Voipy → gear**. Set **Placement** to **Floating**, then select a fixed **Position** to pin the popup to a screen edge or corner. For placement near the bar click instead, set **Position** to **Auto** and turn on **Open Near Click**. The popup does not follow the cursor after opening; shortcut opens use the shell’s normal panel placement, not the mouse coordinates. **Layer → Overlay** puts the floating panel above fullscreen windows if you need that.

To open and close Voipy globally, bind `noctalia msg panel-toggle voipy/voipy:phone-panel` in your compositor. For Niri, add this inside `binds { … }`:

```kdl
Mod+Ctrl+P hotkey-overlay-title="Toggle Voipy" repeat=false { spawn "noctalia" "msg" "panel-toggle" "voipy/voipy:phone-panel"; }
```

## Data and limits

Voipy runs its own Baresip instance and private D-Bus session and leaves `~/.baresip` untouched. Credentials and call history are stored locally in `${XDG_STATE_HOME:-$HOME/.local/state}/noctalia/plugins/data/voipy/voipy/`. Passwords are plaintext in owner-only files, not stored in a keyring. Voipy handles one call at a time.

## Checks

```sh
noctalia plugins lint voipy
python3 -B -m unittest discover -s tests -v
lua tests/test_recent_number.lua
```

The integration tests use a SIP peer on the same machine. The recording test requires the built recording module and Baresip’s `ausine` module; it checks both WAV tracks, manual stop, and finalization on hang-up. It does not verify real-provider compatibility or microphone and speaker audio.
