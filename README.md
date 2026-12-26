# ClassGuard — Camera Management Desktop App

A desktop video management system similar to Hikvision iVMS, built with Python + PyQt6.
It shows cameras and NVRs from several brands on one screen, records them, and adds
face-recognition attendance, emotion monitoring and safety alerts on top of the video.

**[Illustrated guide (PDF)](docs/ClassGuard_App_Guide.pdf)**: every feature, what is built, what is still
pending, and a checklist for trying it on real cameras.

## Features

| Area | What it does |
|---|---|
| **Cameras** | Hikvision, Dahua, UNV, CP Plus, ONVIF or any RTSP camera — wired, PoE or Wi-Fi. Main/sub-stream, background connection test, ONVIF network scan, "get stream address from camera" over ONVIF, step-by-step *Diagnose* report. |
| **NVR / DVR** | Add a recorder, see its status (online, login accepted, locked), import its channels as cameras (using the channel names stored on Hikvision/Dahua recorders), and change video settings, picture (brightness, contrast, name), camera list, disks and time remotely (Hikvision, Dahua, CP Plus, UNV, ONVIF). Imported cameras follow the recorder's IP and login. |
| **Live View** | Device tree, 1/4/6/8/9/16/25/36 windows, drag and drop, saved views, auto-switch, single view, full screen (F11), digital zoom, auto-reconnect, snapshots, still pictures while video connects, event list, PTZ for Hikvision, Dahua/CP Plus and ONVIF. |
| **Recorder alarms** | Listens to the recorders' own events (Hikvision alertStream, Dahua/CP Plus eventManager, ONVIF PullPoint): covered or lost camera, disk failure, line crossing, intrusion, alarm inputs. A smoke detector wired to an input is a fire alarm: red window on top, repeated sound, nearest camera, message to staff. |
| **Sound** | Listen to a camera; speak through it (Hikvision, Dahua, CP Plus). Operators and administrators only, logged, never recorded. |
| **Fisheye** | Cameras of the type *Fisheye* straightened: panorama, four views, or one view moved with the mouse; also in recordings and on the phone page. |
| **School map** | Plans of the school with the cameras on them: state by colour, alerts blink, a click shows the live picture. |
| **Second window** | A camera wall for a second monitor with its own number of windows, group or saved view, and automatic change of pages. |
| **Recording** | On this PC, per camera: off, continuous or motion-triggered (with pre/post-roll), plus manual recording from Live View. 10-minute files that survive a power cut, automatic clean-up by age, total size and free disk space. |
| **Playback** | This PC's recordings: day timeline, 0.5–8×, jump, frame step, snapshot, export as MP4. The recorder's own recordings: pick recorder, channel and time; 0.5–16×, save clips, download a period as MP4. "Video" on an alert jumps to that moment. |
| **Face Enrollment** | People with ID, class and parents' contact; several photos each from a webcam, a CCTV camera or files. Whole lists from Excel or CSV with a folder of photos. |
| **Attendance** | Automatic from cameras with *Attendance Tracking* on: one record per person per day (first seen / last seen), Present / Late / Leave / Absent, holidays and leave, corrections by hand. By class and by lesson (timetable). Reports for a day or month as Excel, PDF or CSV. |
| **Messages** | Alerts to staff and messages to parents by Telegram, e-mail, SMS (MSG91, Fast2SMS, Twilio, others) or WhatsApp Cloud API. Off until an account is set up; parents only with consent; absence messages only after somebody checked the list. Telegram for parents: a letter with a QR code per student connects them with the school's bot; /stop ends it. English, Hindi or Punjabi. |
| **Phone page** | Live pictures, alerts, attendance and finding a person in the browser of phones and other PCs in the school's network. Encrypted, same users and roles, off by default. |
| **Updates** | Looks at the release page once a day, checks the installer's fingerprint, makes a backup and installs with one click. |
| **Person tracking** | Type a name to see where an enrolled person was last seen and their movements. |
| **Mood** | Happy, neutral, sad, angry, fear, surprise, disgust — live on the Expression Monitor and Safety Watch pages, on the Live View windows and in playback (*Mood* switch), with a class mood alarm. Built in, works offline. |
| **Safety Watch** | Finds people (standing, sitting, lying; MoveNet MultiPose). Restricted zones drawn on the picture, an alert when somebody lies on the floor, an alert when more people than chosen are together. Optional YOLO model of your own (ONNX or Darknet) for PPE (`no_helmet`, `NO-Hardhat`, …). |
| **Vehicles** | Reads Indian number plates (one or two lines, BH series) at the gate: log with photo, known and blocked vehicles, alert for unknown ones, Excel import and export. |
| **Languages** | English, Hindi, Punjabi for the daily pages (`app/lang/texts.tsv`). |
| **Alerts** | Snapshot + linked video, cooldown against floods, pop-up and sound for high priority. |
| **Users & security** | Sign-in with Administrator / Operator / Viewer roles, lock screen (recording continues), audit log of who did what, camera and NVR passwords encrypted on disk. |
| **Backup** | Back up / restore (database, settings, face photos, encryption key) and an automatic daily backup (last 7 kept). |

All AI and all recording run on background threads, so the window never freezes.
Cameras that record or use an AI feature connect automatically at start-up, like an NVR.

**What it does not do.** It does not look for flames, smoke, fights or missing helmets in the
picture: no freely licensed method we tried was reliable enough. Fire alarms come from real
detectors at a recorder's alarm input and do not replace the building's fire alarm.

**About moods.** They are estimated from the faces in the picture and are often wrong for
one person at one moment, so use them as a hint to look, never as proof or for decisions
about a student. Faces must be turned to the camera and at least about 25 pixels wide: use
the main stream for classroom cameras. Unsure readings count as neutral, somebody looking
down is not taken for sad, and the class alarm needs several students for a while.

**Wrong passwords.** Recorders lock out a PC after a few failed logins. All channels of a
recorder therefore share one login attempt, and a refused login is not tried again for
10 minutes (*Start All* or *Check status* tries at once).

### Roles

| | Viewer | Operator | Administrator |
|---|:-:|:-:|:-:|
| Live view, playback, attendance, alerts | ✓ | ✓ | ✓ |
| Acknowledge alerts, record, PTZ, export video | | ✓ | ✓ |
| Face enrollment, Safety & Expression monitoring, tracking, vehicles, sound | | ✓ | ✓ |
| Cameras, NVRs, messages, settings, users, backups, delete recordings | | | ✓ |

---

## Install on Windows

Download **[ClassGuard-Setup.exe](https://github.com/amit5042k/class-gaurd/releases/latest/download/ClassGuard-Setup.exe)**
(the newest release), run it, and start ClassGuard. On first start you create the
administrator account. Later versions are offered inside the app.

Tick *Start ClassGuard when I sign in to Windows* in the installer for 24×7 recording.
The installed app includes everything: video decoders, face recognition and mood reading.
Only one copy can run at a time; starting it again brings the open window to the front.

To check an installation: Start menu → *ClassGuard self-test* (writes
`classguard-selftest.txt` in Documents).

## Run from source (Windows, macOS, Linux)

Needs **Python 3.9–3.12** (64-bit).

```bash
git clone https://github.com/amit5042k/class-gaurd.git
cd class-gaurd
```

- **Windows:** `install.bat`, then `run.bat`
- **macOS / Linux:** `./install.sh`, then `./run.sh`

The installer script creates `.venv` and asks whether to add face recognition (prebuilt
`dlib-bin`, no compiler needed). Mood reading works without it, but finds faces less reliably.

Options: `--data-dir PATH` keeps all data in another folder (portable use);
`--self-test` checks every component and exits.

> OpenCV is pinned to 4.x (`opencv-python-headless<5`): OpenCV 5 removed the face and person
> detectors this app uses, and the non-headless wheel conflicts with PyQt6.

## Build the installer yourself

On Windows: `build_windows.bat` (needs Python; Inno Setup 6 for the setup .exe).
It runs PyInstaller with `classguard.spec`, self-tests the result and writes
`dist\ClassGuard-Setup-<version>.exe`.

---

## Camera setup

1. **Camera Management → + Add Camera** (or **ONVIF Discover**, or **NVR / DVR → Import
   channels**).
2. Brand, IP, username, password, channel. Leave *Custom RTSP URL* blank — the hint shows the
   address that will be used — or press *Get from camera (ONVIF)*.
3. **Test Connection**, choose AI features and the recording mode, **OK**.

| Brand | Address built (main stream; sub-stream in brackets) |
|---|---|
| Hikvision | `rtsp://user:pass@IP:554/Streaming/Channels/101` (`102`); channel 3 → `301` |
| Dahua, CP Plus | `rtsp://user:pass@IP:554/cam/realmonitor?channel=1&subtype=0` (`subtype=1`) |
| UNV | `rtsp://user:pass@IP:554/unicast/c1/s0/live` (`s1`) |
| ONVIF / other | `rtsp://user:pass@IP:554/stream1` — or the camera's own URL |

PTZ controls appear for cameras whose type is *PTZ Camera*. Hikvision uses ISAPI, Dahua and
CP Plus use the HTTP CGI API, other brands use ONVIF (uses the camera's HTTP port).

> These paths follow the brands' published APIs. Live view has been confirmed on Hikvision
> recorders; other brands, playback from the recorder, recorder alarms, sound, PTZ and remote
> configuration have been tested with simulators only. If a
> camera won't connect, right-click it in Live View and choose *Diagnose*, or paste its RTSP
> URL from the manual into *Custom RTSP URL*.

---

## Data

Everything is stored in `~/.classguard/` (Windows: `C:\Users\<you>\.classguard\`):
`classguard.db` (SQLite), `settings.json`, `secret.key` (unlocks saved camera passwords),
`faces/`, `snapshots/`, `recordings/cam<id>/<date>/` (cleaned up automatically),
`recordings/exports/` (clips saved from a recorder, never cleaned up), `backups/`,
`logs/classguard.log`.
Databases from older versions are upgraded and their passwords encrypted automatically.
Uninstalling keeps this folder.

Face data is biometric data: inform the people being recorded, obtain any consent your
local law requires, and restrict access to the PC (use Viewer accounts for guards).

---

## Development

```bash
pip install -r requirements-dev.txt -r requirements-ai.txt scikit-image onnx
pip install --no-deps face_recognition
QT_QPA_PLATFORM=offscreen python -m pytest tests
```

More than 600 tests cover URL building, settings, database upgrades, encryption, users and
roles, attendance rules, alerts, zones, recorder logins and lock-outs, remote configuration,
recording (segments, retention, power cuts), playback, backups, moods, the main screens, and
end-to-end runs against simulated RTSP cameras and recorders. The camera simulator needs
GStreamer's RTSP server (`apt install gstreamer1.0-rtsp gir1.2-gst-rtsp-server-1.0
python3-gi gstreamer1.0-plugins-ugly`); those tests are skipped otherwise.

```
app/
  config.py, database.py, models.py, selftest.py
  assets/models/   networks for moods, people and number plates, with their licences
                   (rebuild: packaging/build_*_models.py)
  lang/texts.tsv   Hindi and Punjabi (list of the app's texts: packaging/texts.py)
  core/       stream_manager, rtp_capture, recording, ai_worker, face_engine,
              attendance_engine, expression_engine, class_mood, safety_engine, tracking,
              people_finder, people_watch, plates, vehicles, fisheye, recorder_alarms,
              messenger, reports, school_calendar, people_import, audio, language, updater,
              alerts, camera_manager, diagnose, security, backup, housekeeping
  protocols/  rtsp_diag, login_gate, hikvision (ISAPI), dahua (CGI), device_config,
              onvif_config, device_events, two_way_audio, nvr_playback, nvr_download,
              onvif_handler, ptz, generic_rtsp
  ui/         main_window, login, translate, pages/, widgets/
  web/        the phone page and its HTTPS server
packaging/installer.iss   classguard.spec   build_windows.bat   .github/workflows/build.yml
tests/
```

### Releases

A new version number (in `app/config.py`, `setup.py` and `packaging/installer.iss`) with an
entry in `CHANGELOG.md` is published as a release when all tests have passed. Installers are
signed when the repository has the secrets `WINDOWS_CERT` (a .pfx file as base64) and
`WINDOWS_CERT_PASSWORD`; without them Windows shows "unknown publisher" at the first install.
