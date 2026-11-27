# Weather Report

Weather Report is a lightweight Windows tray app for local weather at a glance.
It stays out of the way, updates automatically, and opens a compact forecast panel
from the system tray.

## Features

- Dynamic weather icon in the Windows system tray
- A fallback weather window if the tray backend fails during startup
- Compact popup with current conditions and a 6-day forecast
- Bundled Fluent-style weather icons for the tray, card, and forecast panel
- Bundled metric icons for rain amount, rain probability, humidity, and wind rows
- Bundled Exo 2 app font; no separate font installation is required
- City autocomplete with up to five location suggestions and saved coordinates
- Enter or Hae confirms the top suggestion; arrow keys choose another match
- The latest submitted city search takes precedence, including its exact location
- Background refreshes preserve the city being edited and the highlighted suggestion
- Repeated location suggestions use a bounded, five-minute in-memory cache
- Temperature, daily high/low, precipitation, humidity, wind, sunrise and sunset
- Near-term precipitation probability based on the next 6 hours, displayed as a
  dash when the hourly data is unavailable
- Hourly rain probabilities follow Open-Meteo's preceding-hour timestamps,
  including partially overlapping hours at the edges of that window
- Automatic weather refresh every 30 minutes
- Failed requests retry after 1, 2, then 5 minutes until recovery; a successful
  refresh restores the 30-minute interval without repeating outage dialogs
- Weather requests and city suggestions respect each service's HTTP 429 or 503
  retry time for up to 24 hours. A geocoding delay still allows forecasts for
  known coordinates.
- After a failed refresh, the popup, tray tooltip, and fallback window show when
  the last successful forecast was received
- Network failures during a city change retry the selected location, not the old city
- Daily metrics and forecast days follow the location's date, including across midnight
- Optional startup shortcut for Windows login, updated without blocking the popup
- Desktop shortcut creation from the tray, also without blocking the popup
- Automatic startup check and manual tray update check when running from a Git checkout

## Requirements

- Windows 11
- Python 3.10 or newer for source installs
- Internet access for weather data

Python dependencies are listed in [requirements.txt](./requirements.txt).

## Install

The Windows executable in release `v0.1.5` is unsigned. If Smart App Control
blocks that version, use the [source installation](#run-from-source).

Windows users can install Weather Report from the latest GitHub Release with
PowerShell:

```powershell
irm https://raw.githubusercontent.com/mikkolaaks0/weather-report/main/install.ps1 | iex
```

The script downloads the latest portable release, verifies it when
`SHA256SUMS.txt` is published with the release, installs it under
`%LOCALAPPDATA%\Programs\WeatherReport`, creates Start Menu and desktop
shortcuts, and launches the app.

Optional install flags:

```powershell
irm https://raw.githubusercontent.com/mikkolaaks0/weather-report/main/install.ps1 -OutFile install.ps1
.\install.ps1 -Startup
```

Useful flags are `-Startup`, `-NoDesktopShortcut`, `-NoStartMenuShortcut`, and
`-NoLaunch`. A custom `-InstallDir` must point to an app-specific
`WeatherReport` folder; the installer refuses broad user, AppData, Programs, or
drive-root paths before replacing an existing install. An existing target must
be a regular directory, not a file, symbolic link, or junction; the uninstaller
applies the same check. A nonempty target must contain the expected files of a
packaged Weather Report installation. On updates, the installer maintains
startup shortcuts belonging to that installation. Use `-Startup` to select
the installation explicitly when another copy already starts at login.
Both scripts resolve a relative `-InstallDir` from the current PowerShell location.
Use the Windows installer to update an existing Inno Setup installation, or
remove it through Windows Settings before switching to the portable package.
Downloads have time limits, and the installer stops only the executable inside
the installation being replaced. An app that exits during that stop is treated
as already stopped; real termination failures still abort the operation.
Package extraction and checksum checks support literal Windows paths, including
directory names containing square brackets. The package is staged beside the
installation so a custom destination can be on a different drive from the
download directory. If the destination becomes occupied during replacement,
the installer preserves it and retains any previous installation backup.
The old startup shortcut is removed only after its replacement has been saved.
Core Python/Tk runtime files are checked before stopping the current app. If an
installation step fails after replacement, recovery restores the previous app
directory and the original desktop, Start Menu, and startup shortcuts, including
removing shortcuts that were created by the failed attempt. Recovery errors are
reported rather than treated as a successful installation.
For releases from v0.1.2 onward, installation also checks that bundled version
metadata matches the selected release and that core icon/font assets exist.
Missing or malformed metadata is rejected before replacing the working app;
the older v0.1.1 package remains supported without that metadata.
When launching is enabled, the installer watches for an immediate exit of the
new app for 1.5 seconds before removing the previous version's backup. An early
exit triggers the same recovery path; this is a startup check, not a full health
check of the running app.

To uninstall the portable install:

```powershell
irm https://raw.githubusercontent.com/mikkolaaks0/weather-report/main/uninstall.ps1 | iex
```

Add `-RemoveSettings` when running a downloaded `uninstall.ps1` file if you also
want to remove saved settings.
The uninstaller leaves processes and shortcuts belonging to other installations
alone. Settings are shared by the user's installations, so `-RemoveSettings`
also resets their saved preferences. It removes the app's settings and logs while
preserving other files and backups in the settings folder.

## Run From Source

Location suggestions appear after a brief typing pause (two characters for exact
names, three or more for prefixes). Enter and Hae use the same selection: the
highlighted result, initially the first one. Pressing Enter before suggestions
arrive waits for the current query's first result. Confirmation finishes editing
and removes keyboard focus from the city field. Escape dismisses suggestions;
another Escape hides the popup. If suggestions are unavailable, confirmation
falls back to the regular name search. Selected coordinates are remembered across
refreshes and restarts, so same-named cities do not silently change location.
When two suggestions have the same name and region, their labels add a municipality,
district, or coordinates to help you choose the right one.
For Finnish places, the selected municipality is also shown on the forecast
when it differs from the place name.
Up to 32 successful suggestion queries are cached in memory for five minutes
from their response, reducing repeated requests while editing. Empty or failed
lookups are not cached, and the cache is not written to disk. Moving the dropdown
without changing its labels preserves its rows and selection without rebuilding it.
Cached suggestions and Enter confirmation remain immediately available while
an unrelated lookup finishes; its stale result cannot replace the selection.
Repeated dropdown layouts reuse fitted labels until the text, width, font, or
display scaling changes. Text fitting preserves Unicode shaping and never
draws an ellipsis wider than the available space.
The popup clock runs only while the card is open and updates immediately on reopening.
The popup, controls, icons, and suggestion dropdown follow the display scaling
reported by Tk at startup, including 150% and 200% displays. Point-sized fonts
and pixel-based layout use the same scale. The popup remains bounded by the
available work area. Moving an already-running app between monitors with different
DPI settings does not currently recompute the layout scale; restart it on the
target display when needed.
Long temperature readings fit within the space before the sun/rain/wind metrics
without losing digits. Normal readings keep their original font size, including
after a longer reading has been displayed.
Closing the app during a popup refresh error also cancels the pending popup
opening, so it cannot access an already destroyed window.
Popup layout does not run unrelated idle callbacks. Window positioning also
stops if the app is closed while Tk is settling pending geometry changes.
After confirmation, switching windows or hiding the popup does not cancel the
search or let its completion steal keyboard focus. Escape or editing the query
still cancels a pending suggestion selection. If a confirmed location's weather
request fails temporarily, refresh retries that location while keeping the last
good forecast visible. A name that cannot be found leaves refresh targeting the
previous location until another search is submitted.
Coordinates resolved by a regular name search are also retained for retries if
the following weather request fails; successful geocoding is not repeated.
Opening the card after a failed request retries its target even when the last
successful forecast is recent. A new submitted search resets the app's retry
backoff. A service's HTTP 429 or 503 retry time still applies when the city
changes. The app keeps the most recent selection for the next attempt.
Opening it after midnight at the forecast location also requests a fresh forecast,
even if the previous request completed less than 15 minutes ago. This uses the
location's UTC offset from Open-Meteo, not the computer's date.
Unknown names return refresh to the previous location and its normal interval
when a previous forecast exists. The displayed forecast keeps its own update
status. Impossible optional values (such as humidity
above 100%, negative wind speed, or wind directions outside 0–360 degrees)
display as missing without hiding valid weather data. Missing sun events during
polar day or night appear as dashes. Actual events at midnight keep their time.
The app downloads only the hourly rain data needed for the six-hour lookahead,
alongside the seven-day forecast.
Suggestions use the existing Open-Meteo geocoding service, with no location
permission or additional dependencies. See its [matching rules](https://open-meteo.com/en/docs/geocoding-api).

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\main.py
```

Weather and city searches verify HTTPS certificates using Certifi's CA bundle
(`certifi>=2026.10.19`, the eMudhra/emSign incident fix). They do not merge the
Windows certificate store or `SSL_CERT_FILE` / `SSL_CERT_DIR` overrides into this
bundle. Certificate verification and hostname checks remain enabled. Networks
that require a private CA for TLS inspection are not supported by this policy.
If the bundle is missing, outdated, or unreadable, requests fail closed and the
app displays a dependency error instead of falling back to system certificates.
After updating a source installation, rerun `python -m pip install -r requirements.txt`
with the interpreter used to launch the app, then restart it. Source self-updates
do not install dependencies. For a project virtual environment, use
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`.
Packaged releases include the bundle; existing EXE installations need a rebuilt
release to receive this code and certificate update.
Certificate verification failures are not retried as transient network errors,
and the weather view identifies them separately from an offline connection.
HTTPS redirects must remain HTTPS at every hop; redirects to HTTP or FTP are
rejected before a request reaches the insecure destination. Redirect response
bodies are closed without reading them, so they cannot bypass the final JSON
size limit or hold the worker while an unnecessary body is drained. A body shorter than
its declared `Content-Length` is treated as an interrupted connection and gets
the same bounded retry as other transient transport failures, even if the
received prefix happens to be valid JSON. Response-size limits still apply
before parsing, without retrying oversized responses.

For a windowless launch, use:

```powershell
.\start_weather_app.vbs
```

Source-mode shortcuts use this launcher so they keep working after a compatible
Python installation is moved or upgraded.
The launcher first checks the project's `.venv\Scripts\pythonw.exe`, then falls
back to installed Python interpreters. Candidates must provide Python 3.10+ and
Tkinter. If no usable interpreter can be started, the windowless launcher shows
an error instead of silently disappearing. It does not install dependencies or
change the selected Python environment.
The local `.venv` is excluded from Git status so installing its dependencies does
not block source updates.
The app replaces startup and desktop shortcuts atomically: an interrupted write
keeps the previous working link intact.
Automatic startup-link repair only changes links recognized as belonging to the
running installation. Opening an older copy or a separate source checkout does
not redirect another installation's startup link. The tray checkmark belongs to
the running copy. To switch copies from the tray, disable startup in the old
copy before enabling it in the new one. Shortcut inspection and creation
preserve Unicode paths and run in the background with a bounded timeout.
PowerShell helpers discover their own edition's modules instead of inheriting a
potentially incompatible module path from the launching shell. This changes only
the helper process environment, not the user's PowerShell configuration.
Already-correct startup links are left unchanged, avoiding an unnecessary second
PowerShell process and disk write. Legacy links and stale link fields are still repaired.

## Build

Release builds require Windows code signing. Configure a publicly trusted
certificate or signing provider as described in [SIGNING.md](https://github.com/mikkolaaks0/weather-report/blob/main/SIGNING.md).
This is required for the Smart App Control fix; checksums alone do not establish
a trusted Windows publisher. Previously downloaded unsigned EXEs need replacement.

The build uses the project's `.venv\Scripts\python.exe` when `.venv` exists,
matching the source launcher. It checks Python 3.10+ and Tkinter before installing
build dependencies. A broken project environment stops the build with a clear
error instead of installing into another Python environment. When `.venv` is
absent, the existing `py`, `python`, and `python3` fallbacks remain available.

Create a signed portable release package after configuring signing:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_release.ps1 -SkipInstaller
```

Create a portable package and an installer, when Inno Setup is installed:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_release.ps1
```

Without signing credentials, use `-AllowUnsigned -SkipInstaller` for a local test
build only. Windows may block it. Release publishing refuses unsigned packages;
a failed configured signer never falls back to unsigned output.

Release artifacts are written to `release/`. `SHA256SUMS.txt` contains only the
artifacts produced by the current build, so unrelated files in `release/` cannot
leak into the published checksum manifest. The build stops before packaging if
the test suite fails.
Archive creation preserves the package's root layout even when the build directory
contains spaces or square brackets.

`app_metadata.json` is the single source for the app version and release date.
Without `-Version`, the build uses its version; an explicit version must match.
The same version is embedded in the executable's Windows FileVersion and
ProductVersion fields and passed to Inno Setup. Build the installer through
`build_release.ps1`, which supplies the required Inno Setup version definition.
Packaged apps show the release date in the popup footer. A source run shows
the date and short commit ID read at startup, or `Lähde: versio tuntematon`
when the Git revision is unavailable.

## Test

The test suite uses Python's standard library and does not need extra test
dependencies:

```powershell
python -m unittest discover -s tests -v
```

Coverage includes:

- Weather payloads, bounded network retries, closed HTTP error responses,
  local-date alignment, precipitation windows, and all mapped WMO codes.
- Autocomplete selection, Enter/Escape bindings, focus changes, superseded
  responses, bounded cache expiry/eviction, exact-location persistence, and retry
  targets after failures.
- Hidden Tk rendering, icon dimensions and transparency, tray failures and
  tooltip limits, background-worker failures, and timer replacement/cleanup.
- Atomic settings and shortcut writes, redirected Windows folders, installer
  rollback, early-exit detection, and source-launcher interpreter selection.
- Git fast-forward/conflict handling, restart detection, inherited repository
  overrides, Unicode paths, hidden untracked files, and release-source validation.
- Release metadata mismatches, hourly probability boundaries across midnight,
  and the fallback window's requested size when the tray is unavailable.
- Outage backoff and recovery, optional metric ranges, manual requests during
  background update checks, and closing or receiving weather during error dialogs.
- Startup-link ownership across installations, Unicode shortcut inspection,
  location-midnight refreshes, and closing during update/restart confirmations.
- Popup clock start/stop, unchanged dropdown layout, release draft retries, and
  protection against replacing published release assets.
- Closing during window positioning, stable popup control geometry, datetime
  limits in hourly data, incomplete forecasts, Tk-less interpreter rejection,
  and refusing installation over files or linked directories.

Windows tests render a hidden popup and inspect temporary `.lnk` files. Git tests
use local repositories without contacting GitHub. Installer and launcher tests
use temporary directories, shortcut snapshots, and an isolated virtualenv with a
short non-UI test program. They do not install the app, launch the user's weather
app, or modify the user's startup settings.
The PowerShell test subprocess uses a clean Git context and its own default module
path. Foreign Git overrides are injected explicitly by their dedicated tests.

## Bundled Assets

Weather Report uses its own transparent PNG weather icon set under
`assets/weather-icons/`. The Tkinter UI alpha-trims and scales these assets for
the compact card, forecast panel, and Windows tray icon. The set covers all
mapped WMO codes, their day/night variants, and startup/error fallbacks.

Metric row icons live under `assets/metric-icons/` and use the same visual style
for rain amount, rain probability, humidity/fog, and wind indicators.

Editable SVG counterparts and the original `assets/logo-source.png` stay in
the repository for asset maintenance. Executable packages include the runtime
PNGs, app icon, fonts, and licenses, but omit these design sources and the
icon directories' development READMEs. Packaging tests check the exact file list.

The app bundles the Regular and Bold cuts of Exo 2 under `assets/fonts/` and
registers them as private runtime fonts on Windows. Users do not need to install
the font manually.

## Publish A Release

The GitHub Actions `Release` workflow builds and publishes a portable release
when a version tag is pushed and the signing provider has been configured
([setup](https://github.com/mikkolaaks0/weather-report/blob/main/SIGNING.md)).
Missing signing credentials stop publication. No local GitHub CLI login is needed. Set the
version and date in `app_metadata.json`, commit and push `main`, then tag that
commit. For example, when publishing version `0.1.5`:

```powershell
git tag -a v0.1.5 -m "Weather Report v0.1.5"
git push origin v0.1.5
```

The workflow requires the reusable `Tests` workflow to pass on both Python 3.10
and 3.13 before building or publishing. Branch pushes and pull requests run the
standalone tests; version tags run them through `Release`, without a duplicate
standalone tag run. It verifies that the tag matches the app
metadata and belongs to `main`, and builds the package on Windows. It uploads the ZIP
and `SHA256SUMS.txt` to a draft release before publishing it. The newest stable
version is marked as Latest. A failed build or upload does not replace it.
Rerunning a failed workflow can reuse the tag's existing draft and replace its
ZIP and checksum. Publishing verifies the checksum manifest against the build
and checks that the uploaded draft contains the expected files. An unexpected
asset, such as a setup executable left by an earlier build, requires a draft
review before publishing. Changes to a published release require a new tag.
Release workflow runs are serialized across tags. Before publishing, the workflow
compares all published stable version tags numerically: retrying an older draft
does not replace a newer version as Latest. A failed version lookup or an
unrecognized stable tag leaves the uploaded release as a draft for inspection.

For local publishing, including optional Inno Setup installers, install GitHub
CLI once and sign in:

```powershell
winget install --id GitHub.cli
gh auth login
```

The publisher refreshes the exact `origin/main` tracking reference even with a
custom Git fetch mapping. It rejects an outdated or diverged local branch
without resetting local work or overwriting remote history.

Update the version and date in `app_metadata.json`, commit the changes, and
publish that version (the script derives the tag from the metadata):

```powershell
powershell -ExecutionPolicy Bypass -File .\publish_release.ps1 -SkipInstaller
```

Publish a specific version:

```powershell
powershell -ExecutionPolicy Bypass -File .\publish_release.ps1 -Version v0.1.5 -SkipInstaller
```

The publish script requires a clean `main` branch, builds the portable package,
pushes `main` if needed, creates and pushes a version tag, and
publishes `release/WeatherReport-portable.zip`, `release/SHA256SUMS.txt`, and the
Inno Setup installer when one was built. The release version is also passed into
the Windows installer metadata.
Publishing checks that the branch, commit, and working tree did not change during
the build, and tags the exact commit that was built. An explicit `-Version` must
match the application metadata, and existing version tags are never overwritten.
The release script verifies the repository root and refuses inherited
repository-local Git overrides before publishing. Untracked files block release
publishing even when Git is configured to hide them from status output.
Locally published tags carry a `[local-release]` annotation so the Actions
workflow does not publish the same version in parallel or override `-Draft`.
Local and Actions publishing share the same draft/upload/finalize implementation.
If a local upload fails, rerun the same command from the same clean commit:
the script reuses only an annotated `[local-release]` tag for that exact commit,
and verifies that local and remote tag objects agree. A missing local copy of
that remote tag can be fetched without replacing another tag. Conflicting tags
and already-published releases are rejected. `-Draft` leaves the completed
assets in a draft, and `-Prerelease` never marks the version as Latest.

The one-line installer uses the latest GitHub Release and verifies the portable
zip when `SHA256SUMS.txt` is present.

## Settings

User settings are stored under:

```text
%APPDATA%\weather-report\weather_settings.json
```

If `APPDATA` is unavailable, the app uses `LOCALAPPDATA`. Invalid settings fields
fall back to defaults, and an unreadable or malformed settings file does not
prevent startup.
UTF-8 settings with or without a BOM are accepted. Reads are capped at 64 KiB;
oversized or excessively nested settings cannot replace a working settings file.
Settings are saved atomically: a failed write keeps the previous file intact and
shows one warning per failure episode. Unsaved changes remain active in the
current session and are retried after a successful weather refresh and on exit.

Unexpected startup, tray, UI callback, and weather-processing errors are recorded locally
in `weather-report.log` beside the settings file, including in windowless runs.
The log rotates at 512 KiB and keeps one backup; logging failure does not prevent
startup. It is not uploaded, and normal weather refreshes are not logged.

## Updates

When running from a Git checkout on the `main` branch, the app can check
`origin/main` for updates. The current `origin` remote is
`https://github.com/mikkolaaks0/weather-report.git`. The tray action
fetches `origin/main`, only applies a fast-forward update to a clean checkout,
asks before updating, and restarts itself after a successful update. Other
branches skip the automatic update path to avoid pulling `main` into local
development work. Source runs also perform the same non-destructive update check
shortly after startup. The check reports the running version and offers a restart
when the checkout has already changed while the app was open.
Manual checks cancel the pending startup check, so the same update is not
offered again seconds later. If a background check is already running, clicking
the tray update action waits for that same check and displays its result instead
of silently swallowing the manual request. An early weather request likewise replaces the
startup weather request; each completed request schedules the next refresh.
The updater clears inherited repository-local Git context and reads Git output
as UTF-8, keeping commands scoped to this checkout and supporting international
filenames on Windows. It also recognizes the usual Git for Windows installation
folders when the launcher has an older PATH. The version check can compare with
GitHub while local changes are present. Installing an update requires a clean
checkout, including untracked files even when Git's status normally hides them.
The check explicitly refreshes the `origin/main` tracking reference even when
the checkout uses a custom fetch mapping or has a local branch with the same
name. The confirmation dialog identifies the offered commit. Before applying it,
the app rechecks the branch, working tree and both revisions after fetching.
A changed revision requires a fresh check. A local branch ahead of GitHub is
reported separately from diverged histories. The update stops if it would overwrite an ignored
local file or if the histories have diverged.
That local restart check works without an internet connection and compares file
content hashes, so timestamp-only changes do not request a
restart and same-size edits with identical timestamps are still detected.
A committed update on disk can be activated by restarting even while unrelated
local edits are present. Uncommitted edits alone do not trigger a restart offer.
Only running code, dependency requirements, launchers, metadata, PNG/ICO assets,
and font files are tracked;
SVG editing sources, the original logo source, and documentation do not trigger
a restart prompt.
Only one update
can run at a time, including confirmation and restart. In-app restarts reuse the
working Python environment instead of searching for another Python installation.
Closing the app while an update or restart confirmation is open cancels that
action; dismissing the dialog cannot start an update or reopen the closed app.
The current process stays open if the replacement cannot be launched or exits
during the initial 1.5-second startup check; this is an early-exit check, not a
full health check. Update failures are shown in a dialog.

The packaged `WeatherReport.exe` does not update itself with Git. Install the
latest packaged version with `install.ps1`; it queries
`https://api.github.com/repos/mikkolaaks0/weather-report/releases/latest`,
downloads `WeatherReport-portable*.zip`, verifies `SHA256SUMS.txt` when
available, and replaces the installed package. The app's tray update action is
therefore available only when running from a Git checkout.

Public releases require verified Windows signatures on the native payload and
installer, and include checksums for download verification. The publisher checks
the final archive again before uploading it.

## Weather Data

Weather data is provided by Open-Meteo:

- [Open-Meteo](https://open-meteo.com/)
- [Terms](https://open-meteo.com/en/terms)
- [Licence](https://open-meteo.com/en/licence)

Third-party notices are listed in [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md).

## License

Weather Report is released under the [MIT License](./LICENSE).
