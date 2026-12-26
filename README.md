# Nexora Pro

Nexora Pro is a Windows desktop utility with a PyWebView interface for game network configuration, automatic Windows network optimization, repeated connection measurements, connection monitoring, and GitHub Releases update checking.

## Requirements

- Windows 10/11
- Python 3.10+ for running from source
- Microsoft Edge WebView2 Runtime

## Run from source

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python nexora_net_optimizer.py
```

On Windows, the app requests administrator approval once at startup for a small, separate DNS worker. The PyWebView / WebView2 interface remains unelevated, so browser rendering and normal UI tasks keep running with standard user privileges. DNS changes and cache flushing are sent over a local Windows named pipe to the already-authorized worker, without another UAC prompt for each action. The pipe is restricted to the original Windows account, rejects remote clients, and verifies the connecting process ID before accepting a request. If startup approval is cancelled, the dashboard still opens, but administrative DNS tools report that authorization is unavailable. The worker exits automatically when the app process exits.

## Internet optimization

The **بهینه‌سازی اینترنت** workspace runs off the UI thread, measures the active adapter and network path, applies safe Windows changes selected from the measured findings, and performs a second complete measurement to show the before/after result.

Each run performs:
- 20 ICMP probes to the local Gateway and three independent public destinations
- Three TCP/443 connection attempts to two public destinations on every run, not only when Ping fails
- Actual UDP DNS queries to the configured resolvers and public DNS pairs
- Wi-Fi signal/channel measurements and adapter packet-error/discard counter deltas

The run automatically applies only the changes supported by the measurements:
- Sets the active AC wireless-adapter power plan to Maximum Performance when Wi-Fi is in use, without changing battery power settings
- Disables Windows device power-down for the active adapter only when local-link, Wi-Fi, or adapter-error findings justify it and the driver currently permits Windows to turn it off
- Replaces DNS only when the current resolver is measured as slow/unresponsive and both servers in an alternative DNS pair pass real DNS queries. The previous DNS configuration is saved and can be restored from the result panel. Domain-authenticated network connections are not modified
- Creates and verifies a persistent Windows QoS policy matching `cs2.exe` so CS2 traffic is marked for higher local network priority

After applying the actions, Nexora repeats the connection measurements and displays the actual actions, their outcomes, and before/after values. A single missing ICMP reply is not classified as confirmed Internet packet loss; repeated TCP connection results are used as a second transport signal.

Windows cannot repair a congested ISP/backhaul, physical cable fault, weak access-point placement, or router radio interference through a client-side setting. QoS markings may be ignored or rewritten by a router or ISP, so they are not a guarantee of lower live game ping. The optimizer does not invent a CS2 server address; the actual in-game route depends on the server to which the player is connected.

## SMTP / OTP setup

Copy `nexora_smtp.example.json` to `nexora_smtp.json` beside the application and fill in your provider's values. Never commit the real config. Environment variables are also supported: `NEXORA_SMTP_HOST`, `NEXORA_SMTP_USER`, `NEXORA_SMTP_PASS`, `NEXORA_SMTP_PORT`, `NEXORA_SMTP_TLS`, and `NEXORA_SMTP_SENDER`.

Port 465 uses implicit SSL; port 587 uses STARTTLS. Actual delivery depends on valid provider settings and network connectivity. Live-provider delivery has not been verified by the repository's unit tests.

## Windows installer

Download `NexoraPro-Setup.exe` from the GitHub Actions artifact or a GitHub Release and run it. The installer provides a welcome page, installation-folder selection, Start Menu shortcut, optional desktop shortcut, and a finish page with an optional launch action. It installs per-user under `%LOCALAPPDATA%\\Programs\\Nexora Pro` and does not require administrator rights to install.

The app requests Windows UAC approval at startup for its dedicated DNS worker; the main window and WebView2 process remain unelevated. After approval, DNS changes and cache cleanup are sent to that worker over an account-restricted, local-only named pipe; the worker verifies that requests originate from the matching Nexora UI process. Individual DNS tools do not prompt again. The worker monitors the main process and exits when the app exits. Closing the main window with its X button or Alt+F4 hides it to the notification area; choose **Exit** from the Nexora tray menu to quit completely. Exit posts a native Windows close message to the WebView2 window, then stops the tray and network workers and releases the single-instance lock.

## Online updates

The app checks the latest stable GitHub Release in `Abol-1213/Nexora-Pro`. It streams `NexoraPro.exe` directly into a temporary staging folder, shows live download progress, verifies the GitHub SHA-256 digest (or checksum sidecar fallback), then closes the running app, replaces its executable, and relaunches the updated version automatically. If Python's TLS trust validation fails on Windows, the updater retries through the inbox Windows `curl.exe` only when it reports the Schannel backend; this uses the Windows certificate store and still requires valid HTTPS certificates. Certificate verification is never disabled. No Setup file or manual installer step is presented during in-app updates. User data remains in `%LOCALAPPDATA%\\NexoraPro`.

Push a matching version tag (for example `v1.0.0`) to trigger the Windows release workflow. Keep `APP_VERSION` in the source and `VERSION` in sync. GitHub Actions builds the EXE and attaches its checksum.

## Build locally

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name NexoraPro --collect-all webview nexora_net_optimizer.py
```

Optional artwork can be added under `assets/`; the source falls back to simple generated artwork when these files are absent.

## Security notes

- SMTP settings, local databases, logs, and executable build output are excluded by `.gitignore`.
- The hard-coded shared VIP key has been removed. The environment-variable gate is not a production licensing backend; production licensing should be validated by a server that keeps secrets off client devices.
- OTPs are generated with `secrets`, expire after 10 minutes, have a five-attempt limit, and resend requests are throttled.
- Passwords are stored as PBKDF2-HMAC-SHA256 hashes with per-user random salts.
- Existing user records are preserved when the OTP database columns are added.

## User data

The application creates `nexora_users.db` locally. Keep backups private and never upload the database to a public repository.
