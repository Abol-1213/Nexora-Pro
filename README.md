# Nexora Pro

Nexora Pro is a Windows desktop utility with a PyWebView interface for DNS configuration, basic ICMP measurements, user sign-up with email OTP, and GitHub Releases update checking.

> **Network measurement note:** the built-in scan measures ICMP response times to the configured addresses. It does not create a VPN/relay tunnel and does not measure the actual UDP route to a game server. DNS changes may not improve game latency.

## Requirements

- Windows 10/11
- Python 3.10+ for running from source
- Microsoft Edge WebView2 Runtime (normally present on supported Windows systems)

## Run from source

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python nexora_net_optimizer.py
```

DNS changes require running the app with Windows administrator privileges.

## SMTP / OTP setup

Copy `nexora_smtp.example.json` to `nexora_smtp.json` beside the application and fill in your provider's SMTP values. **Do not commit the real config file.** The app also supports environment variables: `NEXORA_SMTP_HOST`, `NEXORA_SMTP_USER`, `NEXORA_SMTP_PASS`, `NEXORA_SMTP_PORT`, `NEXORA_SMTP_TLS`, and `NEXORA_SMTP_SENDER`. Use an app-specific SMTP password where your provider requires one.

Port 465 uses implicit SSL; port 587 uses STARTTLS. Delivery still depends on valid provider settings and network access.

## Version updates

The application checks the latest stable GitHub Release in the public repository `Abol-1213/Nexora-Pro`; the repository must be public for the unauthenticated in-app update check to work. When a newer release includes `NexoraPro.exe` and `NexoraPro.exe.sha256`, the app can download the executable and verify its SHA-256 before saving it in the user's Downloads folder. The running app is not replaced automatically. To keep the existing local user database, close Nexora Pro and replace the old EXE in its original installation folder with the downloaded EXE; do not simply run the downloaded copy from Downloads.

To publish a new Windows build, push a version tag such as `v1.0.0`. GitHub Actions builds the executable and attaches the EXE plus checksum to the release. Keep `APP_VERSION` in `nexora_net_optimizer.py` in sync with the tag before building.

## Build locally

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name NexoraPro --icon assets\nexora.ico --add-data "assets;assets" --collect-all webview nexora_net_optimizer.py
```

## Security

- `nexora_smtp.json`, `nexora_users.db`, logs, and executable build output are excluded by `.gitignore`.
- The previous hard-coded universal VIP activation key has been removed. This desktop-only environment-variable gate is not a production licensing backend; production licensing should be validated by a server that does not ship its secret to clients.
- OTPs are generated with `secrets`, expire after 10 minutes, have a five-attempt limit, and resend requests are throttled to one per minute.
- Passwords are stored as PBKDF2-HMAC-SHA256 hashes with per-user random salts.

## Data files

The application creates `nexora_users.db` locally at runtime. Back it up privately; never upload it to a public repository.
