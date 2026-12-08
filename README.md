# Webplayer

A local video library for viewing Mac-hosted videos in a TV browser. The Mac Inbox dashboard and TV player share one Python server.

## Start on macOS

Install Python 3.9 or newer and FFmpeg with FFprobe. The launcher adds the usual Homebrew paths to its search path.

1. Double-click `Start Webplayer.command`. The Mac dashboard opens at `http://127.0.0.1:8002/inbox`.
2. Drag videos onto the dashboard or place them in the `Inbox` directory beside the launcher.
3. Select files, choose a quality for each, and start the queue. Prepared MP4s appear in `Ready`.
4. Copy the TV address from the dashboard and open it on a TV connected to the same network.

To use the terminal menu, run `./Start\ Webplayer.command --terminal`. Keep the server terminal open during playback. Press **Ctrl+C** in that window to stop it.

## Playback

- **Weiterschauen** lists started videos and their saved positions. The regular library opens a video from the beginning.
- Click the video picture to play or pause. With the video focused, left and right jump 15 seconds. Use **Vollbild** for the player’s fullscreen controls.
- **Synchronisieren** accepts SRT and WebVTT subtitles. Subtitle files and applied timing settings are stored locally for the selected title.
- Applying an audio shift generates an MP4 with the original video stream and adjusted stereo audio. The browser restores the current position when it switches files.

## Conversion

The dashboard offers up to 720p, 1080p, or 4K. Conversion preserves aspect ratio and uses H.264 Constrained Baseline, 25 fps, and AAC stereo when audio is present. **Schnellimport** is available when FFprobe reports a compatible progressive H.264 video and, where present, AAC-LC stereo audio. It copies the video and audio streams into MP4.

The Inbox dashboard is accessible only through the Mac’s loopback interface. The TV library is served over HTTP on the local network. Video files, queue inputs, subtitle files, generated audio copies, and watching history are local data outside version control.
