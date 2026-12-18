# Mac Control: implementation and maintenance

The [HTTP API guide](API.md) documents all current Mac Control routes, request
checks, authentication, errors and the first integration use case. Its machine
companions are the [full Mac Control OpenAPI](../packages/contracts/mac-control.openapi.json)
and [API/use-case manifest](../packages/contracts/mac-control-api.json). See the
[contract index](../packages/contracts/README.md) for artifact ownership.

The separate [DevBox Notifier integration guide](integrations/mac-control.md)
documents the activity card's browser → Mac Control → notifier pull path,
endpoint/authentication inventory, polling behavior, private network exposure,
failure responses and machine-readable contract bundle. The bridge does not
replace this server's existing telemetry, authentication or hardware controls.

A private intranet dashboard for display brightness, keyboard backlight, sound, separate built-in keyboard and trackpad switches, fan control, CPU, Intel GPU, and AMD GPU temperatures, USB-drive mount controls, and live system activity. The controls are at the top; the temperatures sit beside the fan buttons. No cloud service, Docker, package install, CDN, or account is required.

## Host battery and Tailscale indicators

`host_status.py` provides authenticated `GET /api/host-status`. It uses read-only
`/usr/bin/pmset -g batt` and `tailscale status --json --peers=false`, with two-second
command timeouts and a shared, locked ten-second cache refreshed on demand. CLI
discovery covers `/usr/local/bin`, `/opt/homebrew/bin`, the standard Tailscale app
bundle and PATH. `HostStatus(battery_reader=, tailscale_candidates=)` lets another
platform supply its own battery reader (returning the `battery_status()` shape) and
Tailscale paths; the defaults are `pmset` through `HostStatus.run` and the macOS
list above, with PATH still checked last. Connected requires Running plus Self.Online=true; only a summary
is returned, without peers or account details. Failed reads replace previous data
with explicit unavailable states. No privileged helper or Tailscale setting changes
are needed. `web/host-status.js` polls every ten seconds after completion while
visible and authenticated, discarding late responses on pause/sign-out.

## Claude plan usage pill

`claude_usage.py` writes `.runtime/claude-usage.json` (0600, atomic replace,
an exclusive lock on `claude-usage.lock` from `persistence.exclusive_lock`: `flock`
on macOS, an `msvcrt` byte lock on Windows) from two Claude Code sources, and reads it for
the dashboard. Only usage windows are stored. Session IDs, paths, prompts, model
data, spend, credits and credentials are never stored. Mac Control sends nothing
over the network for this feature.

- **Status line relay** (`main`, `relay`): run by Claude Code as its
  `statusLine` command. Keeps `rate_limits.five_hour` and
  `rate_limits.seven_day` (`used_percentage`, `resets_at`), prints
  `5h N% · 7d N% · Fable N%` from the merged file, and always exits 0.
- **Usage check** (`UsageProbe`, `query_usage`, `parse_probe`): `HostStatus`
  calls `poke()` whenever it refreshes its cache. This happens only while an
  authenticated, visible dashboard requests host status. At most every five
  minutes, a background thread runs
  `claude -p --input-format stream-json --output-format stream-json --verbose --no-session-persistence --strict-mcp-config --setting-sources ''`
  from the home directory with `DISABLE_AUTOUPDATER=1`. It sends only the
  `initialize` and `get_usage` (`skip_behaviors: true`) control requests,
  reads up to 4 MiB of output until the usage reply, and kills the process
  after 30 seconds. No user message is sent, so no model request is made. The
  CLI is found at `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`,
  `~/.claude/local`, `~/.local/bin/claude.exe` (Windows) or `PATH`. The check keeps `five_hour` and `seven_day`
  (`utilization`, ISO `resets_at`) and per-model weekly windows from
  `model_scoped`, falling back to `limits[]` rows with `kind=weekly_scoped`.
  Names must be printable and at most 40 characters; at most 4 are kept. A
  reply without per-model data (a cached answer) keeps the stored list; an
  explicit empty list clears it. Failures are logged once per distinct fixed
  message, never with CLI output. `get_usage` is experimental in Claude Code,
  so parsing is defensive.

Merging keeps the highest usage for reports whose `resets_at` values are within
an hour of each other, so an idle session cannot lower a newer reading. A later
window replaces an earlier one, and a window missing from a report keeps its
previous value. `usage_status()` reports a missing file as `not-configured` and
an invalid file, or one over 4 KiB, as `unavailable`. It turns windows past
`resetsAt` into null and omits expired `modelWeekly` entries. The pill in
`web/index.html` sits in `.topbar-modes` with the graphics toggle.
`renderClaudeUsage()` in `web/host-status.js` rounds and clamps for display,
shows `—` for null 5h/7d windows, and shows the Fable window (or the first
per-model window) only when one is reported. It dims readings older than 30
minutes and lists every window with its Manila reset time in the tooltip.

`renderUsageReset()` shows a `Resets in H:MM:SS` countdown for Claude fiveHour
and Codex windows reporting exactly 300 minutes. A shared one-second browser
timeout recomputes from resetsAt using the current clock, without extra polling.
It pauses when hidden, signed out or unloaded; resume fetches fresh host status.
Missing/expired windows hide the timer; expiry clears the old percentage to `—`
without assuming a new unused window. Timer spans disable live announcements.

Responsive layout: Claude and Codex share a flex group so they stay together.
At laptop widths (701–1600px), each pill stacks its windows and hides meters;
the group can wrap below the graphics toggle. On mobile the windows also stack,
the icons hide, and both provider names stay visible.

## Codex plan usage pill

`codex_usage.py` runs a shared demand-driven background check from `HostStatus`
on authenticated requests. It finds the Codex CLI through PATH, the Codex or
ChatGPT app bundle, `~/.local/bin`, `/opt/homebrew/bin` or `/usr/local/bin`, and
last, only when `LOCALAPPDATA` is set (Windows), the Codex app's
`%LOCALAPPDATA%\Programs\OpenAI\Codex\bin\codex.exe`.
`query_usage()` starts `codex app-server --listen stdio://` from the home
directory, completes the initialize/initialized handshake, and requests only
`account/rateLimits/read`. It terminates and reaps the child after the reply;
a timer kills it after 30 seconds and total stdout is capped at 1 MiB. It never
starts a thread, prompt or turn. Codex handles its own authentication. Mac Control
never reads its credential files; stderr and raw RPC errors are discarded.
The protocol is documented in the [official OpenAI documentation](https://learn.chatgpt.com/docs/app-server).

`parse_usage()` selects only the `codex` bucket from `rateLimitsByLimitId`, falling
back to the legacy `rateLimits` view only when the map is absent. It validates
primary/secondary percentages, epoch reset times and integer window durations.
`UsageProbe` checks at most every 300 seconds, never concurrently, and retains
only the latest sanitized reading in memory. Failures log only fixed messages
and preserve that reading and its timestamp. Missing CLI and failed first reads
are explicit. Expired windows become null. Nothing is written to runtime state.
`renderCodexUsage()` shares the Claude pill's meters, thresholds, freshness and
Manila time formatting, but derives duration labels from reported minutes and
clears readings when signed out. The two provider names remain visible on mobile.

## Dashboard interaction behavior

Mobile navigation uses sticky tabs, content-sized panes, a viewport-sized minimum
workspace and explicit scroll-position preservation. Main scroll anchoring is
disabled on mobile so replacing telemetry cannot move the selected section. Tab
keyboard focus uses preventScroll. USB cards keep their DOM identity during
polling, and mount actions invalidate older in-flight drive polls.

`web/chart-inspector.js` attaches hover, tap and keyboard inspection to overview,
expanded and daily energy SVGs. Tooltips use recorded samples rather than
interpolated values, label Manila timestamps and units, preserve missing-data
gaps, and redraw their crosshair during live updates. Expand buttons have their
own 44px targets so they do not intercept chart interaction.

For encrypted drives, password submissions explicitly request Mount. The Python
manager invokes unlock only while the current target is actually locked. Native
mount errors on already-unlocked volumes are returned directly; requiresPassword
is reserved for targets still locked. Unlock diagnostics are classified into fixed
permission/authentication/general messages without returning raw command output.
Passwords remain on stdin and are never stored.

## One-command install and update

From a checkout of this repository, run as your normal Mac user:

```sh
./install.command
```

This builds all seven native helpers (brightness/audio/media, a display-only Off guard, metrics, USB drives, fans, built-in inputs, and graphics), installs the privileged fan, input, and graphics services, deploys the dashboard, enables automatic startup, guides macOS permissions, and opens the dashboard. It asks for a new dashboard password only on first setup. Existing passwords, remembered sign-ins, saved levels, and unchanged helper installations are preserved. Administrator authentication is requested once when privileged helpers need installation or replacement. Do not run the entire installer with sudo; the web service runs as your normal user.

Requirements: macOS 13 or later and Apple Command Line Tools. If the tools are missing, the command opens Apple's installer; finish it and run the same command again. Hardware support is verified on this Intel MacBook Pro; other models can expose different fan, sensor, and input interfaces.

macOS privacy approval still requires your clicks. When prompted, enable **Mac Control Inputs.app** in **Input Monitoring**, and **Mac Control Media.app** in **Accessibility**, then return to Terminal and press Enter. The installer opens the appropriate settings via each app, restarts the input helper to refresh its permission, and checks the result. These permissions cannot be silently granted. If an app is missing from the list, use + and ⌘⇧G to select the app at the printed path. Inputs start enabled when their helper starts.

Run the same command again to update everything. Current helpers are compared against the complete built payload and launchd configuration, so unchanged privileged helpers are kept without an unnecessary restart or permission reset. **update-controls.command** is a compatibility alias for this full installer. The individual helper installers remain available for maintenance.

Optional checks:

```sh
./install.command --check    # Build/check everything without service or password changes
./install.command --no-open # Install and report outstanding permissions without opening apps
```

The input app is installed at `/Library/PrivilegedHelperTools/Mac Control Inputs.app`. The media app runs as your user at `~/Library/Application Support/Mac Control/.runtime/Mac Control Media.app`. Hardware, USB, and graph polling remain viewer driven; installing does not enable idle graph collection.

## Open the dashboard

- On the host Mac: **http://localhost:8765**
- On your local network: **http://YOUR_MAC_IP:8765**; use the Network button for the host address.

Use the dashboard password. **Remember this device** keeps a device signed in for 30 days, including after service restarts. Without it, the browser receives a session cookie with a 24-hour server limit. **Sign out** revokes that device’s session.

Network addresses can change. The **Network** button shows the addresses found when the service starts. Devices must be able to reach one another on the LAN; browser local-network permissions, guest-network isolation, and firewalls can affect connectivity.

## Persistent background service

Use the full installer above for initial setup. To start an already installed dashboard, double-click **start.command**, or run this from the source folder:

```sh
/usr/bin/python3 service.py start
```

The first start installs a per-user launchd service. It starts automatically at login, restarts if it exits, and continues independently of Terminal, Codex, the browser, and VNC connections. It creates its own sleep-prevention assertions while running; it does not depend on Screen Sharing keeping the Mac awake. The display may still sleep. This is a login service, so the Mac user must sign in after a reboot; shutdown, explicit system sleep, and lid-close sleep are not overridden.

The default installation is stored in `~/Library/Application Support/Mac Control`; its launch agent is `~/Library/LaunchAgents/local.maccontrol.server.plist`. Saved passwords, sessions, restoration levels, compiled helpers, and logs live in the active installation's `.runtime/` directory, private to your Mac user. A service installed directly in a checkout runs from that checkout instead; keep that folder at its installed path. `python3 service.py status` reports the active paths. See [the mbp15 runbook](machines/mbp15.md) for this machine's checkout installation.

Commands from the source or deployed application folder:

```sh
/usr/bin/python3 service.py status
/usr/bin/python3 service.py stop
/usr/bin/python3 service.py start
/usr/bin/python3 service.py restart
/usr/bin/python3 service.py update
/usr/bin/python3 service.py uninstall
```

**Stop** stops the dashboard and releases its sleep assertions; automatic startup remains enabled for the next login. **Restart** restarts only the dashboard. **Uninstall** removes automatic startup and retains saved data. **Update** uses the existing installation location and restarts the service while preserving its authentication database and settings. For a checkout installation, it keeps running from that checkout. For a temporary foreground server without automatic startup, first stop the service, then run `python3 server.py` directly.

To change or reset the password, run `python3 password.py`. It automatically targets the deployed database when the persistent service is installed and signs out all devices. Passwords are salted PBKDF2 hashes; session tokens are also hashed. Passwords are never saved in browser local storage.

## Controls

- **Graphics selector:** Auto / Intel / AMD in the header selects the macOS GPU policy on battery and AC power. Install the dedicated helper once with `install-graphics-helper.command` (included in the full installer); switching modes then works without password prompts. It accepts only the three fixed modes and status via a private socket for the installing user and root. A temporary status-read failure cannot block switching back to Auto. Starting or updating the helper preserves the GPU policy and does not restart the fan/input helpers. External displays require discrete graphics. `uninstall-graphics-helper.command` removes the helper without changing the selected policy.
- **Display / keyboard switches:** Off sets brightness to 0%; On restores the last positive level. The display switch adjusts brightness rather than sleeping the Mac. Off saves a separate `displayOff` flag and starts a small brightness-only guard, which corrects macOS/VNC resets back to zero within about two seconds even without viewers. On/nonzero brightness releases and reaps that guard before writing the new level. The previous positive level is protected from reset drift. The flag survives dashboard-service restarts; no new administrator setup is needed. Keyboard Off also pauses automatic keyboard brightness, and On restores its previous automatic setting. Ambient light can override the visible keyboard illumination; the dashboard reports that condition.
- **Sound switch:** Off mutes without changing the saved volume; On unmutes and restores the last positive volume if it was set to zero. The volume slider preserves mute. Unsupported audio outputs show unavailable controls.
- **Presets:** Workday sets 75% display, 45% keys, 30% sound and unmutes. After hours sets 35%, 25%, 15% and unmutes. Quiet time sets 50%, 30%, 0% and mutes. Only supported controls are applied. A hardware error is reported; prior successful operations remain applied.
- **Media keys:** previous, play/pause, and next send standard macOS media keys. Enable the deployed `.runtime/Mac Control Media.app` helper in **System Settings → Privacy & Security → Accessibility**. The dashboard’s media setup dialog shows the exact path. The active player determines playback.

## Built-in keyboard and trackpad

**Built-in keyboard** and **Built-in trackpad** are independent On/Off buttons near the top. On accepts input; Off blocks that physical device. These controls are separate from keyboard backlight. The helper matches only Apple's internal SPI/FIFO keyboard and trackpad interfaces; external keyboards, mice, Touch Bar, and remote/VNC input are excluded.

On the host Mac, double-click **install-input-helper.command** and enter the Mac login password locally in Terminal. The full `install.command` handles this together with the fan helper; this individual script is also available for maintenance. It builds and installs the locally signed app `/Library/PrivilegedHelperTools/Mac Control Inputs.app` and `/Library/LaunchDaemons/local.maccontrol.inputs.plist`. The app is selectable in the Input Monitoring picker; the old raw executable is not. The daemon runs the app’s executable as root. Opening the app from your login session requests permission and opens Input Monitoring. The dashboard automatically detects it; it does not claim an unknown device is Off before setup. If macOS denies access, add **Mac Control Inputs.app** at that app path in **System Settings → Privacy & Security → Input Monitoring**. The exact denial appears on the dashboard.

The native helper uses IOKit exclusive device access, retains the device only while disabled, and releases it to enable input. It has no input logging, key remapping, arbitrary device selector, or network listener. Its private Unix socket accepts only the installing Mac user and root, with fixed keyboard/trackpad on/off, status, restart, and enable-all commands. The ordinary web server never runs as root.

Both inputs start enabled. This was verified by disabling both and restarting the input helper, which returned both to On. Selected Off states survive a browser close or VNC disconnect while the input helper keeps running. Helper exit/crash or a Mac restart releases the devices; Off is not saved across restarts. To restore both without the dashboard, run **enable-inputs.command** over a remote Terminal session. If permission changes require a helper restart, run **restart-input-helper.command**; this uses the private socket and restores both inputs without another administrator prompt. **uninstall-input-helper.command** releases the devices and removes the helper. The helper blocks waiting for commands while idle; input status is checked only by visible, authenticated dashboard pages, every five seconds with a server cache.

The device match is deliberately limited to this Intel MacBook's internal interfaces. Unsupported models show unavailable controls. IOKit may require different permissions on newer macOS versions; it fails visibly without suppressing other devices. Exclusive access is documented by [Apple's IOHIDDeviceOpen reference](https://developer.apple.com/documentation/iokit/1588670-iohiddeviceopen).

## Fans and temperatures

**Auto** gives fan management back to Apple and is the default when the administrator helper starts. **Max** sets every supported fan to its own firmware-reported maximum RPM. **Target** regulates cooling against the CPU temperature you enter. Choose Target to reveal the temperature field. Enter 50–85°C; it saves when focus leaves the field (or on Enter), without an Apply button. Auto and Max hide both the temperature field and curve. Choose Constant to reveal one independent RPM slider per fan; each saves when released and is limited by that fan’s firmware minimum and maximum. Actual RPM and maximum RPM are shown for each fan; fans can take a few seconds to reach their targets.

Fan mode is independent of viewer presence and VNC: selected Constant, Max, or Target modes continue until another mode is selected or the helper restarts. The helper returns to Apple management on normal exit and initially starts in Auto after a restart. The dashboard saves confirmed fan selections and reapplies the saved mode, Target temperature, or Constant RPMs after its service starts at login. The web server itself always runs as your normal user.

macOS requires administrator access for fan writes. On a fresh installation, double-click **install-fan-helper.command on the host Mac** and enter the Mac login password in Terminal. The dashboard detects the helper automatically. This one-time installer places a root-owned fixed-command helper at `/Library/PrivilegedHelperTools/local.maccontrol.fans` and a launch daemon at `/Library/LaunchDaemons/local.maccontrol.fans.plist`. Its private Unix socket accepts only that Mac user and root, and only Auto, Max, bounded per-fan Constant RPMs, a bounded CPU-temperature target, and status checks. It has no network listener or arbitrary command/SMC-write endpoint. Use **uninstall-fan-helper.command** to restore Apple Auto and remove it. Updating the helper preserves the previously selected supported mode; a boot/restart initially starts in Apple Auto until the dashboard restores its saved selection after login.

CPU, Intel GPU, and AMD GPU temperatures come from separate AppleSMC sensors and are displayed prominently with the fan controls. Sensor labels identify CPU die/proximity, Intel GPU, and AMD GPU diode/proximity. The Radeon Pro 560 is shown even while macOS powers it down, with an explicit sleeping state. Available SMC temperatures remain labeled with the sensor and sleeping state. Missing sensors remain unavailable; values are not simulated. The sensor/fan implementation is verified on this Intel MacBook Pro; other Mac models and macOS versions can expose different keys.


### Predictive target-temperature control

Version 4 of the fan helper forecasts CPU temperature 20 seconds ahead, aiming
2–5°C below the selected target. Every two seconds it samples CPU die temperature,
CPU utilization, and each fan's actual RPM. It learns a first-order thermal model:

```text
dT/dt = a + b × (T − 40)/40 + c × CPU_load − d × actual_fan_fraction
T_forecast = T + 20 × heating_rate
fan_fraction = clamp(actual_fan_fraction + (T_forecast − (target − headroom)) / (20 × d), 0, 1)
RPM_i = minimum_i + fan_fraction × (maximum_i − minimum_i)
```

Load and fan fractions run from 0 to 1. The coefficients use exponentially
weighted least squares with a ten-minute decay time, a regularized starting
model, and physical bounds. This small online fit uses the
[standard forgetting approach](https://www.mathworks.com/help/ident/ref/recursivels-system-object.html)
to give recent performance more influence. The heating rate uses the measured
trend and rising CPU load; unmodeled heat, such as GPU activity, is captured in
the temperature trend. Thermal-model error increases headroom up to 5°C. A temperature
floor keeps cooling available near the goal even during a brief falling reading.

Fan demand increases by at most 15 percentage points per second and decreases
by at most 1.5 points per second. At the target, or at 90°C, maximum cooling
bypasses the ramp limits. Each fan stays within its firmware RPM limits. Missing
CPU temperature or fan feedback, or a failed write, returns management to Apple.
Sleep/sampling gaps discard stale trends and resume conservatively. The target
is a cooling goal; sudden workload spikes and insufficient cooling capacity can
still cause it to be exceeded.

The root-private file `/var/db/local.maccontrol/fan-learning.json` stores a model
checkpoint (fitted coefficients, accumulated fit statistics, error estimate, and
learned-sample count) independently of its raw sample list. Each usable interval
is used for learning immediately. The last 300 raw thermal/load/fan samples
(about ten minutes) remain capped for low overhead; raw records older than
24 hours are removed automatically. Existing sample-only logs are learned from
before any expiration. Checkpointed samples are never replayed a second time.

The helper saves at most once per minute and on normal shutdown. It flushes a
private temporary file to disk, then atomically replaces the checkpoint and raw
log together, so cleanup retains the learned statistics. A failed save leaves
the previous file intact, keeps session learning active, reports a warning, and
retries on the next maintenance pass. On restart it restores the model and
continues fitting new observations while discarding stale trends and starting
in Apple Auto. Learning persists even when the raw log becomes empty; new
observations still receive greater weight so the controller continues adapting.

Cleanup runs on startup and once per minute in every fan mode, including when
Target is disabled, without taking extra telemetry samples. The fan uninstaller
removes the checkpoint and raw log. They contain no dashboard credentials,
network counters, or file activity.

Target mode works with helper version 2 and newer; predictive Target needs
**version 4**. The dashboard identifies older Target as a legacy curve and offers
the helper update. Constant mode still requires version 3. Run
`install-fan-helper.command` on the host Mac to install version 4; it preserves
the previously selected fan mode. If the helper is not running when the installer
starts (for example after an interrupted update), it restores the dashboard's saved
selection in `.runtime/fan-settings.json` instead of the hardware's Apple Auto
state. This update does not restart the input helper.

`launchctl bootout` returns before launchd has removed the old job, so the fan,
input and graphics installers wait (up to 30 seconds) until
`launchctl print system/<label>` no longer finds it before `bootstrap`.
Bootstrapping earlier fails with `Bootstrap failed: 5: Input/output error`
(launchd logs `37: Operation already in progress`); if the wait expires, the
installer stops with a message and can simply be run again.

### USB hard drives

The drive list is dynamic, with individual **Mounted / Unmounted** buttons for eligible formatted external USB drives. The names shown on your dashboard come from the attached drives; no drive names or identifiers are hardcoded. Additional USB drives appear automatically on the next visible-page metadata refresh (about every ten seconds), without configuration changes. Pressing Mounted normally unmounts all volumes on that physical USB drive; pressing Unmounted mounts them again without disconnecting the cable. Disconnected drives remain identified on the page. The app tracks volume UUIDs rather than relying on changing `disk2`/`disk3` numbers.

Unmounting removes filesystem access, flushes through normal Disk Arbitration, and allows the enclosure to idle where supported. It **does not switch off USB power or guarantee that the motor stops**. Electrical power-off needs support from the enclosure or an individually switched USB hub. The app keeps the USB device registered so it can be remounted remotely. The dashboard saves successful mount/unmount selections by UUID and reapplies them to connected drives during startup, with bounded retries for disks that appear late or are busy. macOS can mount the drive again on a later USB reconnect; this is not an electrical power switch.

A busy drive returns an error and stays mounted; there is no force-unmount operation. Internal disks and protected system mount points are excluded by the native helper, and identity/external-USB checks are repeated before every action. No formatting, eject, or arbitrary disk commands are exposed.

Drive status uses cached Disk Arbitration and I/O Registry metadata. It does not scan files, query free space, or poll SMART. The page refreshes mount metadata every ten seconds while visible, with a shared server cache; there is no drive polling loop when nobody is using the dashboard. Disk controls run as the ordinary Mac user, independently of the fan helper.

## Low-load live monitoring

The server shares a single sampler across all viewers. It samples every **two seconds**, only while an authenticated, visible dashboard requests updates. Hidden/closed pages explicitly release their viewer lease. A lost network connection expires within five seconds. Once the last viewer leaves, the sampler blocks on a condition variable: it does not poll sensors or launch native helpers while idle. A read already in flight may finish.

The page does not run a hidden polling timer. It resumes sampling on visibility return. The removed laptop preview has no remaining DOM or continuous decorative animation.

Graphs retain the last two minutes:

- CPU: total utilization across all cores, normalized to 0–100%, from Mach CPU tick deltas.
- GPUs: separate Intel HD Graphics 630 and AMD Radeon Pro 560 cards, each with its own utilization history and power state. Device names come from the PCI registry. macOS AGC explicitly reports when a GPU is powered down; a sleeping GPU has zero utilization and is labeled Sleeping. When active, each card uses that GPU’s own driver counter, with no substitution from the other GPU. A missing active counter is shown as unavailable. Monitoring does not request a Metal device or wake the discrete GPU.
- `metrics.sample_delta()` adds `nvidiaGpu`, `nvidiaGpuInfo` and `nvidiaTemperature` only when a sample reports an NVIDIA GPU or temperature (for a non-Mac reader). Mac samples never do, so Mac responses are unchanged.
- Network: separate download/upload byte rates, summed over active physical IP interfaces using 64-bit counters and elapsed sample time. VPN, loopback, and peer-to-peer virtual interfaces are excluded to avoid duplicate traffic.

Temperature and RPM display readings use the same viewer-driven sampler. In Auto, Constant, and Max, the fan helper waits for commands, waking once per minute only for log retention while idle. In Target, it samples CPU temperature, CPU load, and actual fan RPM every two seconds even with the page closed, because cooling regulation must continue. It updates RPM targets when needed; the graphs and network/GPU monitoring still pause without viewers. Missing samples create gaps, not invented data.

## Persistent power and energy

`power.py` runs a separate ten-second background sampler using `metrics --power`, which reads only SMC `PSTR` (System Total). On mbp15 this is signed fixed-point `sp87`; power is decoded in watts without polling CPU, GPU, network, thermals, or fan registers. This sensor is internal system power, excluding charger conversion losses. Sensor-key references follow [Stats](https://github.com/exelban/stats/blob/master/Modules/Sensors/values.swift).

The authenticated `GET /api/power?hours=1|12|24` endpoint returns current watts, chart history, today's cumulative Wh, recorded seconds, and daily totals. Invalid windows return 400. The browser requests it every ten seconds while visible; backend logging continues without viewers. The current value is unavailable after 25 seconds without a valid reading. Chart bucketing preserves gaps and averages power values within continuous segments.

Private `.runtime/power.sqlite3` (0600 inside 0700 `.runtime`) retains 24 hours of raw readings and 90 calendar days of daily totals, including today. Daily boundaries use `Asia/Manila`, independently of the host or viewer timezone. Trapezoidal energy integration divides watt-seconds by 3600 and splits intervals at midnight. Intervals over 25 seconds, missing readings, wall/monotonic clock disagreement, or service restarts do not accumulate assumed energy. Saved totals survive restarts; no pre-install history is invented. Daily rows include recorded seconds, making partial coverage visible. The dashboard shows a separate midnight-to-now cumulative graph and a daily log dialog with a line chart and an expandable table.

## Shared core portability

The shared modules (`auth`, `persistence`, `tailscale_serve`, `metrics`, `power`,
`controls`, `brightness`, `drives`, `host_status`, `claude_usage`, `codex_usage`,
`webcore`, `dashboard_api`, `contract_check`) are also imported unchanged by a
downstream Windows port that pins this repository as a git submodule. Keep them
standard-library only and Python 3.9-compatible (the Command Line Tools
interpreter): no `match`, no runtime `X | Y` annotations without
`from __future__ import annotations`, no parenthesized multi-item `with`, no
`zip(strict=)`; `test_python_compat.py` checks this. Platform seams must keep
macOS defaults identical: the exclusive lock, the `.exe` CLI candidates,
`CREATE_NO_WINDOW` (0 on POSIX), the `HostStatus` reader and candidate
arguments, and the NVIDIA keys described above. The shared web scripts read an
optional product profile instead of hard-coding Mac wording and GPUs; see
[Dashboard profile](#dashboard-profile).

HTTP module map:

- `webcore.py` is the shared HTTP, security and session core.
  `DashboardHandler(BaseHTTPRequestHandler)` holds the source, Host, forwarding,
  Origin and `Sec-Fetch-Site` checks, the rejected-POST drain, the 4096-byte JSON
  body check, security headers, request logging, cookies and sessions, and
  table dispatch. A product sets `server_version`, `cookie_name`, `setup_error`,
  `static_files` (`'/path'` → `(Path, mime)`; HTML is rendered for the Serve
  prefix only when proxied) and `routes` (`(method, path)` → `Route(handler,
  session)`), and implements `site()` (a `Site` of auth store, allowed hosts,
  port, Serve config, sign-in attempts and their lock) and `services()`. GET
  checks the network, then the route (session first when required), then static
  files, else 404 JSON. POST checks the network (draining a rejected body), then
  the body (400), then the route; an unknown POST path needs a session before its
  404. The standard handlers are `session_status`, `login` (sign-in and
  loopback-only first setup, 8 failures a minute per source) and `logout`.
- `dashboard_api.py` holds the endpoint handlers both products share: host
  status, power, stats (with lease, history, status and leave), presets, state,
  control, toggle, media, drives, docs and contract files, plus
  `hardware_state()`, which normalizes control state. Each handler keeps its own
  error handling; there is no catch-all, so an uncaught error still ends the
  connection without a response.
- `server.py` keeps Mac Control's route table (`ROUTES`, every `/api` path),
  the `mac_control` cookie, the `MacControl` Server header that `service.py`
  checks, the static file list, and the Mac-only handlers (graphics, fans,
  inputs, connection, file activity). `Handler.site()` and `Handler.services()`
  read the module globals on every request.
- `contract_check.py` is a standard-library JSON Schema subset validator used by
  conformance tests; the server does not import it.
- `packages/contracts/host-status.schema.json` is the single host-status
  contract (see the API guide).

`test_http_characterization.py` pins the HTTP behaviour (status codes, messages,
headers, check order and cookie attributes) that the extraction had to keep;
`test_webcore.py` drives the core through a minimal second product.

## Dashboard profile

The shared web scripts (`app.js`, `chart-inspector.js`, `stats.js`, `power.js`,
`host-status.js`, `drives.js`, `guide.js`) can serve another product's page
unchanged. That page describes itself in an optional JSON data block, which is
parsed and never executed, so it needs no Content Security Policy change:

```html
<script type="application/json" id="dashboard-profile">{"sliders": ["brightness", "volume"]}</script>
```

`app.js` parses it right after defining `$` into `globalThis.dashboardProfile`.
A missing block, invalid JSON, or anything other than a JSON object gives `{}`.
`dashboardCopy(key, fallback)` returns `dashboardProfile.copy[key]` unless that is
missing or `null`; an empty string is kept. Mac Control's own `index.html` has no
profile, so every default below is the literal the scripts used before the seam
existed and macOS behaviour is unchanged. Code inside test-sliced regions
(`host-status.js` usage pills, `drives.js` `changeDrive`) reads
`globalThis.dashboardProfile?.…` inline instead of calling a helper.

| Key | Default | Read by | Effect |
|---|---|---|---|
| `sliders` | `["brightness", "keyboard", "volume"]` | `app.js` | Level controls rendered and bound. Presets compare only these (plus mute); the preset tooltip names the keyboard only when it is listed; a preset result's `skipped` list is filtered to these plus `mute` before it is reported. |
| `gpus` | `[{prefix:"gpu", key:"intelGpu", vendor:"Intel", badge:"INTEGRATED", color:"#a79abd"}, {prefix:"amd", key:"amdGpu", vendor:"AMD", badge:"DISCRETE", color:"#c49b79", canSleep:true}]` | `stats.js` | One stat card per entry, in order: it reads `key` and `` `${key}Info` `` from each sample and writes `#<prefix>-stat-value`, `-stat-name` (sample name, else `badge`), `-stat-detail`, `#<prefix>-chart` (line `color`, aria label and inspector name `<vendor> GPU`). The same list builds the `activityViews` entries keyed by `prefix`, between CPU and RAM. `canSleep` appends the powered-down sentence to the chart's aria label. |
| `temperatures` | `[{element:"cpu", key:"cpuTemperature", label:"CPU temperature", gpuKey:null}, {element:"gpu", key:"intelTemperature", label:"Intel GPU", gpuKey:"intelGpuInfo"}, {element:"amd", key:"amdTemperature", label:"AMD GPU", gpuKey:"amdGpuInfo"}]` | `stats.js` | One reading per entry into `#<element>-temperature` and `#<element>-temperature-label`; `label` is shown when the sample has no sensor label; `gpuKey` names the GPU info whose `state:"sleeping"` marks the reading as powered down. |
| `drives.confirmUnmount` | absent (false) | `drives.js` | When true, the first tap on a mounted, unlocked drive shows `drives.labels.confirm` for 4 seconds and only a second tap within that window unmounts. Mounting and unlocking stay one tap. |
| `drives.labels.<key>` | see below | `drives.js` | Drive button, accessible-name and state wording. |
| `copy.<key>` | see below | `app.js`, `stats.js`, `power.js`, `host-status.js` | Product wording. |

`copy` keys and defaults:

| Key | Default | File |
|---|---|---|
| `applyError` | `Your Mac could not apply this change.` | `app.js` (`api`) |
| `timeoutError` | `The Mac took too long to respond. Check the connection and try again.` | `app.js` (`api`) |
| `deviceName` | `Your Mac` | `app.js` (`#device-name` until state names the device) |
| `brightnessOffNote` | `Off · stays off` | `app.js` |
| `brightnessZeroNote` | `Off · previous level saved` | `app.js` |
| `mediaDescription` | `Your Mac’s media keys, right here.` | `app.js` |
| `mediaSetupDescription` | `One-time Accessibility setup for media keys.` | `app.js` |
| `syncWaiting` | `WAITING FOR YOUR MAC` | `app.js` |
| `syncDone` | `IN SYNC WITH YOUR MAC` | `app.js` |
| `footerOnline` | `LOCAL FIRST. ALWAYS.` | `app.js` |
| `footerOffline` | `WAITING FOR A LOCAL CONNECTION` | `app.js` |
| `unreachable` | `Could not reach your Mac.` | `app.js` |
| `presetUnavailable` | `unavailable on this Mac.` | `app.js` (preset result toast) |
| `loginIntro` | `Enter your password to control your Mac.` | `app.js` |
| `loginSetupElsewhere` | `Set your dashboard password once on the host Mac at localhost:8765, then sign in here.` | `app.js` |
| `networkNote` | `The Mac must stay awake and this service must stay running.` | `app.js` |
| `networkMissing` | `No local network address found. Connect the Mac to Wi-Fi or Ethernet.` | `app.js` |
| `startError` | `Unable to connect to the Mac service. Keep the server running, then reload.` | `app.js` |
| `statsWaiting` | `Waiting for your Mac` | `stats.js` |
| `osName` | `macOS` | `stats.js` (GPU detail tooltips, powered-down labels) |
| `powerDetail` | `Whole-Mac system power · readings every 10 seconds.` | `power.js` |
| `claudeSetupHint` | `Claude plan usage is not set up: add the Mac Control status line to Claude Code (see README)` | `host-status.js` |
| `codexSetupHint` | `Codex plan usage: install Codex and sign in with ChatGPT on the host Mac (see README)` | `host-status.js` |

`drives.labels` keys and defaults: `mounting` `Mounting…`, `unmounting`
`Unmounting…`, `unlock` `Unlock`, `mounted` `Mounted`, `unmounted` `Unmounted`,
`confirm` `Tap again to eject`; accessible-name verbs `unlockAction` `Unlock and
mount`, `unmountAction` `Unmount`, `mountAction` `Mount`, `confirmAction`
`Confirm unmount`; state lines `stateLocked` `Locked · password required`,
`stateDisconnected` `USB disconnected`, `statePartial` `Some volumes are
mounted`, `stateUnmounted` `Unmounted · available to remount`. The
`changeDrive` result toast is not parameterized.

Two more seams need no profile entry: when `/api/state` includes
`brightnessNote`, it replaces `Built-in display` as the brightness note (Mac
Control's state never includes it), and `renderStats` ends by dispatching
`document` event `dashboard:stats` with the stats response as `detail`, so a
product script can render extra readings from the same sample (Mac Control has
no listener).

Likewise `render` in `app.js` ends every render (each `/api/state` read, control,
preset or media response, and connection change) by dispatching `document` event
`dashboard:state` with the current `/api/state` body as `detail`, or `null` before
the first read and after logout, so a product script can react to state without a
second poll (Mac Control has no listener).

### Elements the shared scripts need

A product page that loads the shared scripts must contain these, or a lookup
throws:

- `app.js`: `main`, `.panel-tabs`, `#panel-controls`, `#toast`,
  `#connection-label`, `#device-name`, `#sync-label`, `#footer-status`,
  `#logout`, `#brightness-note`, `#volume-note`, `#audio-output`,
  `#display-sleep` (with a `.state-label`), `#display-sleep-note`,
  `#media-description`, `#auth-dialog`, `#auth-title`, `#auth-intro`,
  `#login-form`, `#login-submit`, `#login-submit-label`, `#login-error`,
  `#password-input`, `#confirm-password`, `#confirm-password-section`,
  `#remember-device`, `#network-device`, `#network-dialog`, `#lan-url`,
  `#connection-note`, `#copy-url`. For every control `C` in `sliders`: `#C`,
  `#C-value` and `[data-control="C"]`. Every `[data-power="C"]` button needs a
  `.power-label` and a `[data-control="C"]` card.
- `stats.js`: `#stats-status` (with a `span`), `.stats-section`,
  `#cpu-stat-value`, `#cpu-stat-detail`, `#cpu-chart`, `#ram-stat-value` (inside
  a `.stat-card`), `#ram-free-value`, `#ram-stat-detail`, `#ram-chart`,
  `#download-stat-value`, `#upload-stat-value`, `#network-stat-detail`,
  `#network-chart`; for every `gpus` entry `#P-stat-value` (inside a
  `.stat-card`), `#P-stat-name`, `#P-stat-detail` and `#P-chart`; for every
  `temperatures` entry `#E-temperature` and `#E-temperature-label`; the activity
  dialog `#activity-dialog` (with a `form`, `.eyebrow` and
  `.activity-time span:first-child`), `#activity-title`, `#activity-detail`,
  `#activity-summary`, `#activity-values`, `#activity-chart`,
  `#activity-status`, `#power-detail-windows`, `#memory-available`,
  `#memory-available-value`, `#memory-available-total`,
  `#memory-available-percent`, `#memory-available-ring`. Each
  `[data-activity="X"]` button needs an `activityViews` entry `X`, its chart
  and, for the non-power views, `#X-stat-detail`.
- `power.js`: `#power-watts`, `#power-live`, `#power-updated`, `#power-energy`,
  `#power-history-start`, `#power-history-chart`, `#power-energy-chart`,
  `#power-note`, `#power-daily-open`, `#power-daily-dialog`,
  `#power-daily-chart`, `#power-daily-rows`, `#power-daily-empty`,
  `#power-daily-total`, `#power-daily-count`, `#power-daily-today`,
  `#power-daily-note`.
- `host-status.js`: `#battery-status`, `#battery-percent`, `#battery-fill`,
  `#battery-detail`, `#tailscale-status`, `#tailscale-label`, `#claude-usage`,
  `#claude-note`, `#claude-five-hour`, `#claude-seven-day`, `#claude-model-week`,
  `#codex-usage`, `#codex-note`, `#codex-primary`, `#codex-secondary`. Each
  window holds `strong` and `.claude-meter i`; `#claude-model-week` and both
  Codex windows hold `.claude-window-label`; `#claude-five-hour` and both Codex
  windows hold `.usage-reset`.
- `drives.js`: `#drive-cards`, `#drives-status`, `#drive-unlock-dialog`,
  `#drive-unlock-form`, `#drive-unlock-title`, `#drive-unlock-description`,
  `#drive-unlock-submit`, `#drive-unlock-error`, `#drive-password`,
  `label[for="drive-password"]`.
- `guide.js`: `#dashboard-guide`, `#guide-dialog`, `#guide-status`,
  `#guide-content`.
- `chart-inspector.js`: none.

Optional (guarded; a no-op when present, as on Mac Control):

- `#dashboard-profile` and `meta[name="mac-control-base"]`.
- `#graphics-toggle` and its `[data-graphics]` buttons.
- `#keyboard-note`, `#keyboard-auto` (with its `.state-label`).
- `#media-help`; `#help-dialog` and `#helper-path` are used only from its
  click handler.
- The level-control elements of a control not in `sliders` (for example
  `#keyboard`, `#keyboard-value`, `[data-control="keyboard"]`), provided no
  `[data-power]`, `[data-step]` or `[data-max]` button targets it.
- The fan-control box, keyed on `#fan-auto` (`const fanUi`). Without it,
  `renderFans` and every fan, target-form and fan-setup listener are skipped;
  with it, all of `#fan-constant`, `#fan-target`, `#fan-max`, `#target-form`,
  `#target-curve-preview`, `#target-curve-label`, `#constant-controls`,
  `#constant-fans`, `#cpu-target-input`, `#fan-setup`, `#fan-mode-description`,
  `#fan-readings`, `.fan-section`, `#fan-help-dialog`, `#fan-help-title`,
  `#fan-help-intro` and `#fan-installer-path` are required.
- GPU card and temperature elements of entries not in the profile lists (for
  example the `#amd-*` card or `#gpu-temperature`).
- Collections read with `querySelectorAll` may be empty: `[data-icon]`,
  `[data-graphics]`, `[data-step]`, `[data-max]`, `[data-power]`,
  `[data-preset]`, `[data-media]`, `[data-activity]`, `[data-power-hours]`,
  `[data-guide]`, `[data-panel][role=tab]` and dialogs.

`inputs.js` and `notifier-activity.js` (Built-in inputs and file-transfer
progress) are Mac Control page features and are not part of this set.

`test_web_interactions.py` loads the shared scripts in page order on a fake DOM
in JavaScriptCore: without a profile it checks the Mac defaults above against
their literal text, and with a product profile on a page that omits the
graphics toggle, keyboard backlight, media help, fan box and AMD card it checks
the overrides, the guards and the two-tap unmount.

The two JavaScriptCore suites load macOS's framework by default. To run them on
another system, point `MAC_CONTROL_JSC_LIBRARY` at a build of the
JavaScriptCore C API, for example the GTK `libjavascriptcoregtk-6.0.so.1`
shipped with Playwright's WebKit bundle, with `LD_LIBRARY_PATH` set to that
bundle's `lib` and `sys/lib` directories; without the variable they are skipped
off macOS.

## Local access boundary

The dashboard listens on IPv4 port 8765 and rejects public client IPs. It checks Host and Origin, requires a password, rate-limits sign-in attempts, and uses revocable HttpOnly/SameSite cookies. It exposes only specific hardware operations, with no arbitrary shell endpoint. A POST rejected by the source, Host or Origin checks first reads and discards up to 64 KiB of its declared body (2-second limit) so closing the connection cannot reset it before the client reads the 403. Direct LAN access is HTTP for a trusted intranet; its traffic is not encrypted. The optional Tailscale Serve mount provides HTTPS within the tailnet. Do not forward the dashboard port to the internet.

For loopback-only foreground operation, use `python3 server.py --host 127.0.0.1`. A custom port is supported by the foreground server; the supplied persistent service uses 8765.

## Validation and implementation

Run checks with:

```sh
python3 -m unittest test_auth.py test_controls_metrics.py test_visibility_fans.py test_drives_target.py test_inputs.py test_installer.py test_brightness.py test_persistence.py
```

126 checks cover authentication, remembered sessions, logout, restoration levels, keyboard auto-mode, counter deltas/resets, missing sensors, fan command validation, independent Constant RPM targets and firmware bounds, input command separation and validation, unknown input states, permission denials, Unix socket transport, installer password preservation and fresh setup, signed-app payload comparison, build-failure ordering, and viewer-driven start/stop behavior. The live fan Max mode was verified against both fans’ reported maximum targets. Target mode was verified running at a 70°C goal with changing cooling demand, then returned to Auto. Both USB drives were unmounted and remounted through the live browser and restored to their original mounted state. Target blur-to-save and conditional Target/Auto UI were verified in the live browser. Constant mode was confirmed in firmware with independent 5,550/5,140 RPM targets applied from the two sliders without an Apply button; the original 60°C Target mode was restored after testing. The native base curve’s bounds and monotonicity were checked across every supported target. The persistent service was terminated deliberately and verified to restart automatically with HTTP 200. Desktop and mobile layouts were inspected. The complete installer passed native-build preflight and a live `--no-open` installation, preserving the existing password and remembered sessions while skipping unchanged privileged helpers. Input Monitoring is enabled; media Accessibility remains a user-approved setting and was reported as pending during that run. A simulated 6% brightness reset was corrected to 0% with zero dashboard viewers and zero telemetry reads; Display On released the guard and persistent Off resumed after a service restart.

Native files use Apple’s Command Line Tools, which are already installed on this Mac. `native/controls.m` handles brightness and sound; `native/brightness.m` and `brightness.py` keep the built-in display at zero only while persistent Off is selected; `native/metrics.m` and `native/smc.h` read system statistics and thermals; `native/fans.m` and `native/fan_target.h` implement the bounded fan helper and background target loop. `native/drives.m` uses Disk Arbitration for USB mount controls; `native/inputs.m` implements exclusive access for the two internal input interfaces. Input-helper compilation, app signature, and device matching were verified. The corrected app was installed and Input Monitoring allowed. The daemon was restarted once to pick up that permission; both keyboard and trackpad were independently seized and released through the live dashboard, with both left enabled. `install.command` and `installer.py` coordinate the full setup; `build_controls_app.py` creates the selectable Accessibility app. The Python server uses only its standard library. Apple brightness and SMC interfaces are private and can change after an OS update. Unsupported controls fail visibly.

See `THIRD_PARTY_NOTICES.md` for AppleSMC protocol/sensor references adapted from [Stats](https://github.com/exelban/stats). Brightness interface references include [nriley/brightness](https://github.com/nriley/brightness) and [macos-keyboard-backlight](https://github.com/noluyorAbi/macos-keyboard-backlight).

Selected display brightness/Off, keyboard backlight/auto mode, sound level/mute, fan mode and values, and connected USB mount choices now restore after service restart and reboot followed by login. Private settings use atomic writes with file synchronization; updates preserve deployed settings. Startup recovery retries only failed groups for about a minute and then exits without graph sampling. Keyboard and trackpad disable states are intentionally never saved across their helper/Mac restart. Restart behavior is covered by simulated boot-default tests and a live dashboard-service restart; a full Mac reboot was not performed.

USB cards list only currently connected eligible user drives, including unmounted drives available to remount. Saved UUID preferences do not create disconnected cards or duplicates after a reformat. EFI system partitions are excluded using both their media label and partition-type identifier.

The Control Center layout puts activity graphs first and groups backlight/automatic brightness with Built-in Inputs. Typography uses 16px body text, a 14px minimum for secondary labels and chart axes, and larger headings and values. Buttons and switches have at least 44px targets. The shell fills the window width without a maximum-width cap. Cards reflow with viewport width; compact reading rows remove reserved whitespace while retaining the readable type scale. The main content scrolls below the header with scrollbar tracks hidden. Expanded charts also fill the available width, with summaries arranged across the dialog. Mobile tabs expose controls, inputs, cooling, and USB drives. Click or tap a System activity block to open a larger live chart with current, average, and peak values. Escape, the close button, or tapping the backdrop closes it and restores focus. The separate Keep display off toggle saves `displaySleep` in the private control settings. It requests macOS display sleep (including attached displays) and supervises a small display-only guard while enabled. Turning it off wakes the display and restores positive brightness; a positive brightness/preset request also clears sleep intent. Both choices survive service restart and reboot followed by login. Startup never replays physical keyboard/trackpad Off states. Actual display sleep, external-wake correction, release, and restoration after dashboard-service restart were checked live.

Panel stacks use content-sized cards. Target/Constant controls and additional drives expand their own stack as needed. SVG chart coordinates match each rendered chart size, so axis labels keep their 14px display size in both overview cards and expanded dialogs. Resizing redraws the charts. The activity grid uses five, three, or two columns; power charts become full-width cards on mobile. Dialog copy, daily tables, helper instructions, and file-transfer progress use the same readable type scale.

Encrypted APFS volumes can be unlocked from the password dialog. Passwords are passed through stdin to the fixed native USB helper and macOS diskutil, never argv or saved state. Both layers validate eligible external USB identity before unlock; line breaks/NUL/oversize inputs are rejected. APFS lock metadata is read only for unmounted candidates. Mounting targets eligible volumes instead of the synthetic APFS container. Locked saved selections wait for manual password entry rather than repeatedly attempting unlock at startup. UI retry/success/field-clearing flows are tested against simulated encrypted volumes; connected user drives were left mounted throughout validation.

Daily energy history uses a fixed 90-calendar-day line chart. Lines connect consecutive recorded days and break across unrecorded days; missing dates are never plotted as zero. Zero-energy days remain valid points. Today is an open point, with partial-day coverage labeled. The dialog shows logged total, recorded-day count, and today’s energy; the table is available under Daily values. The overview groups current draw in the power header above two equal-width plots.

## Tailscale Serve mount

`tailscale_serve.py` loads optional `.runtime/tailscale-serve.json` at startup
(maximum 4096 bytes). Its `origin` must be an exact lowercase HTTPS hostname
under ts.net; its `path_prefix` must contain only slash-separated alphanumeric,
underscore or hyphen segments. Invalid configuration fails startup. An absent
file leaves direct local/LAN operation available.

A forwarded request is accepted only from loopback with exact configured Host
and X-Forwarded-Host, X-Forwarded-Proto=https, and no Tailscale-Funnel-Request.
Any forwarded headers without that trusted context are rejected. POST Origin
must equal the configured HTTPS origin; cross-site requests remain rejected.
Serve strips the `/mc` mount before forwarding, so backend routes stay `/api/*`.
The server rewrites HTML asset/home links and the mac-control-base meta tag for
that context; `appPath()` prefixes all fetches, including the stats leave call.
No extra dashboard process or backend port is needed.

The proxy's loopback connection never grants localhost setup/helper-path
privileges. HTTPS login/logout cookies retain HttpOnly/SameSite=Strict and add
Secure with Path=/mc/ (the configured prefix plus slash). Local/LAN cookies
retain Path=/. Failed logins through Serve share the proxy's loopback rate-limit
bucket. Existing sessions are still validated by the same auth store.
See the [mbp15 runbook](machines/mbp15.md) for publication and removal commands.


## Dashboard API coverage and in-app documentation

Documentation revision 1.6.0 describes 33 GET/POST operations. Fan and graphics
status have direct GET endpoints. StatsMonitor.snapshot accepts no viewer for
passive history without waking or leasing the sampler. PowerLog.raw_samples
returns stored observations without chart buckets under the existing monitor
lock; retention remains 24 hours of detail and 90 days of daily totals.
Hardware/native measurements and private runtime contents are not writable.

web/presets.json is the shared preset source; GET/POST /api/presets read/apply
it. Applying a preset uses the existing hardware manager and skips unavailable
capabilities. Application is sequential, stops on an error and can partially
succeed; returned state/applied/skipped describe a handled 409. Runtime/transport
failures require re-reading state. It does not change privileged helper APIs.

The header ? has a title tooltip and opens a native modal. web/guide.js renders
repository docs/UI.md and docs/API.md returned by authenticated GET /api/docs.
The DOM renderer uses text nodes instead of innerHTML; repository-relative
references are descriptive text, HTTP(S) links open with noopener/noreferrer.
Native modal focus, Escape, close and backdrop dismissal are preserved; tables
scroll within the modal. /api/ui serves dashboard-ui.json, and /api/openapi.json
plus its bridge and host-status schema references serve only explicitly allowed
contract files, never arbitrary paths. All existing authentication, no-store and network checks apply.
The HTML links and API calls preserve Tailscale Serve's configured prefix.
Update both guides, local contracts, UI map and both memory companions together.
