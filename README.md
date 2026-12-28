<img align="right" width="284" src="docs/preview/fixture.gif" alt="The Blender startup animation shows the electrodes and a suspended drop">

# PTI / CTI Assistant

A Windows companion for proof tracking index (PTI) and comparative tracking index (CTI) tests on insulating materials.

The engineer operates the test equipment. The assistant keeps the checklist, readings, timers and specimen results together across 13 steps. You can enter a reading from a phone at the bench and see it appear on the PC.

**[Quick start](#quick-start) · [Phone setup](#use-a-phone-at-the-bench) · [Reports](#session-files-and-reports) · [Windows build](#build-the-windows-app)**

<br clear="right">

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/preview/desktop-light.png">
  <img src="docs/preview/desktop-dark.png" alt="Test setup with the workflow on the left, measurements in the centre and IEC notes on the right">
</picture>

[Dark desktop](docs/preview/desktop-dark.png) · [Light desktop](docs/preview/desktop-light.png) · [German test screen](docs/preview/warning-de.png)

## Quick start

If you already have the Windows build, double-click **PTI CTI Assistant.exe** in a folder where you can save files. The executable includes the artwork and animations.

To run the source, install Python with Tkinter and Git. Open PowerShell in the folder where you want the project.

```powershell
git clone https://github.com/Axioms-biz/PTI-CTI-Assistant.git
cd PTI-CTI-Assistant
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe pti_cti_assistant.py
```

The first launch opens in German. Choose **EN** in the sidebar for English. Click the startup animation or press any key to skip it.

## A session at the bench

| Steps | What the assistant records |
| --- | --- |
| 1–2 | Operator, sample ID, material, test type and specimen details |
| 3–8 | Equipment checks, measurements and controller settings |
| 9–11 | Electrical checks, timer status and readings |
| 12 | A separate result, drop count and notes for each specimen |
| 13 | The session summary and report files |

If **Next** is dimmed, check the message beside it and the feedback beneath the fields. The reference panel follows the current step. On small windows, the notes move below the instructions.

The workflow follows SOP M 2855, version 03, and includes IEC 60112 reference notes. Use the approved procedure for your laboratory. Keep the test under continuous supervision. Camera detection can miss a flame.

## Use a phone at the bench

<img align="right" width="176" src="docs/preview/mobiledark.png" alt="German setup fields in the phone browser">

1. Connect the phone and PC to the same trusted local network. The PC can use Ethernet.
2. On the PC, open **Camera / Phone → Camera / Phone settings**.
3. Scan the QR code under **Phone** or open the full link in your phone browser.
4. Switch languages on the PC. The phone should show the same step in the new language.

Keep the desktop app open. It serves the phone page over local HTTP on port `8765` by default. The link contains a control token. Keep the link and QR code private and keep the port off the public internet.

If the page times out, check whether guest Wi-Fi isolates devices. If the PC has changed networks, reopen settings and scan the current code.

[Phone in light mode](docs/preview/mobilelight.png)

<br clear="right">

### Camera and alerts

By default, the app starts camera monitoring on **Run test**. You can change that setting, pick the camera and adjust sensitivity under **Camera / Phone**.

Push alerts use **ntfy**. Subscribe to the topic shown in settings and use **Send test push** to check delivery. Photo attachments are off by default. Enabling them sends a camera snapshot through the configured ntfy server.

## Session files and reports

The app saves sessions in `reports/session_*.json` beside the script or executable. On launch, it can offer to resume an unfinished session. Local preferences, the phone token and the notification topic live in `pti_config.json`. Keep these files private.

**Export report** marks the session as finished and writes three files with the same base name.

| Format | Contents |
| --- | --- |
| TXT | Human-readable test report |
| CSV | One row per recorded specimen, including result, drop count, notes and time |
| JSON | Full session state, including the checklist and measurements |

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| Ctrl + Enter | Advance or save the current specimen |
| Alt + Left | Go back |
| Ctrl + L | Switch between German and English |
| Ctrl + T | Switch between dark and light themes |
| Ctrl + E | Export the report |
| F5 | Toggle camera monitoring |
| F1 / F2 | Open help / IEC overview |

## Build the Windows app

From the project folder, use the virtual environment created above.

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe build_app.py
```

The build writes **PTI CTI Assistant.exe** to the project folder. For automatic rebuilds, run the following command and leave the window open.

```powershell
.\.venv\Scripts\python.exe build_app.py --watch
```

The watcher builds once at startup, then watches the project folder for changes to Python files, artwork, animation archives and text files. If Windows locks the running executable, close the app within five minutes so the watcher can replace it.

**Watch and rebuild.cmd** uses the default Python installation on your PATH. It works by double-click when that installation has the dependencies and PyInstaller.

<details>
<summary>Source and artwork</summary>

| File | Role |
| --- | --- |
| `pti_cti_assistant.py` | Tkinter interface, guided workflow, validation and reports |
| `phone_server.py` | Local server and mobile browser interface |
| `flame_camera.py` | Camera frames and flame detection |
| `notify.py` | Push notifications |
| `startup.frames`, `instruments.frames` | 108 startup frames and 24 frames for each of the 13 steps, rendered in Blender |
| `PTI.ico`, `pt-mint.png`, `pt-ink.png` | Windows icon and theme-specific logo artwork |

</details>
