# ~/xxx — tools and experiments

Personal scripts on the WSL desktop: torrent-tracking tools, graphics toys, and the DLA Circle simulation.

**Contents**

- [Python environment](#python-environment)
- [Torrent tools](#torrent-tools): Freshness Checker, Freshness Stats, Ubuntu Batch Fetch, Verify, Seed Audit, Payload Audit, Sizes, Official Probe
- [Graphics and games](#graphics-and-games): 3D Pipes Screensaver, WSL GPU Health Check, Curses Maze, Pixel Erase Demo (Permutation vs Deck-of-Cards), Center Attractor, Center Walker Fill, Older snapshots
- [DLA Circle](#dla-circle): Python version, Preset launchers, Rust version, Benchmark commands, Performance baseline, Optimization history
- [My own early programs](#my-own-early-programs-my-stuff): `my-stuff/`, ported from Python 2

## Python environment

Currently pinned to **3.12.16** via `.python-version` → pyenv-virtualenv `xxx-py31216-pgo-static`, a static PGO+LTO build (system gcc 15, full RELRO, Homebrew stripped from the environment):

```bash
CC=/usr/bin/gcc-15 AR=/usr/bin/gcc-ar-15 RANLIB=/usr/bin/gcc-ranlib-15 LDFLAGS="-Wl,-z,relro,-z,now" \
  PYTHON_CONFIGURE_OPTS="--disable-shared --enable-optimizations --with-lto" \
  pyenv install 3.12.16:3.12.16-pgo-static
```

`--disable-shared` matters: pyenv builds a shared `libpython` unless told otherwise, and calls through a shared library cost speed. Ubuntu's own `/usr/bin/python3` is static for the same reason. Benchmarks on Ubuntu 26.04 (2026-12-07), negative is faster than the previous shared 3.12.16 PGO+LTO build:

| Python | Freshness replay | CPU-heavy pure Python |
|---|---:|---:|
| 3.12.16 static (pin) | −5% to −6% | −9% to −17% |
| 3.14.10 static | about even | −12% to −23% |
| 3.14.4 static | about even | −13% to −20% |
| Ubuntu 3.14.4 | +3% to +4% | −15% to −28% |

So 3.12 static is the fastest for the torrent tools, and 3.14 static is a few percent faster still on CPU-bound loops. 3.14's experimental JIT (`PYTHON_JIT=1`) made no measurable difference. 3.15.2 (gcc 16.2, clang 21/22 tail-call) builds were slower than 3.12 on the replay. PGO+LTO itself is worth ~12–15% over a plain build.

`3.14.10-pgo-static` is installed but not used. If a CPU-heavy script ever merits it, give that script its own env: list a second env on a later line of `.python-version` and use a `#!/usr/bin/env python3.14` shebang in that script. The system Python is never used, so nothing is ever installed with system pip.

Install the third-party packages with `pip install -r requirements.txt`. It lists only the packages the scripts import directly (requests, pygame, numpy, PyOpenGL, numba, windows-curses on Windows) and leaves their own dependencies to pip. The torrent tools need only `requests`; the rest is for the graphics scripts.

Run test modules by name, e.g. `python -m unittest test_torrent_freshness test_torrent_verify test_pipes test_my_stuff`. A bare `python -m unittest` would also pick up `test_pygame.py`, a pygame window test that opens a window and waits for you to close it.

## Torrent tools

For the torrents seeded from `/mnt/d/Downloads/Torrents` (qBittorrent runs on Windows; these scripts only read its files). In rough order of use:

- **Find new releases:** Freshness Checker, then Freshness Stats for run history.
- **Download:** paste-and-fetch each UPDATE, or Ubuntu Batch Fetch for the whole Ubuntu family at once.
- **Check downloads:** Verify, against each project's published checksums.
- **Monthly housekeeping:** Seed Audit (demand), Payload Audit (pairing), Sizes (disk use), Official Probe (has a project started publishing its own torrent?).

### Freshness Checker

Run from `~/xxx`:

```bash
./torrent_freshness.py

# Or explicitly with Python
python3 torrent_freshness.py

# Use a custom torrent directory
./torrent_freshness.py --torrent-dir /mnt/d/Downloads/Torrents

# List checks without running upstream fetches
./torrent_freshness.py --list-checks

# Print a timing summary to stderr after the run
./torrent_freshness.py --timings

# Print all per-check timing rows
./torrent_freshness.py --timings --timings-all

# Print the top 20 slowest checks
./torrent_freshness.py --timings --timings-top 20

# Include setup-phase timings (filenames, prewarm_shared, make_checks, dispatch, worker_join)
./torrent_freshness.py --timings --timings-phases
```

Run the local test suite:

```bash
python3 -m unittest test_torrent_freshness.py

# Or via the script wrapper
python3 torrent_freshness.py --self-test
```

Quick filters with `--only`:

```bash
# Check only selected distro families
./torrent_freshness.py --only arch,ubuntu,kali

# Manjaro and Ubuntu only
./torrent_freshness.py --only manjaro,ubuntu

# Pop!_OS only
./torrent_freshness.py --only popos
```

Notes:
- `--only` accepts comma-separated family/name filters. A filtered run is construction-aware: it skips the shared-URL prewarm and skips resolving dynamic families (Ubuntu series, Rocky EOL, Rescuezilla policy) that the filter excludes, so e.g. `--only arch` never touches Ubuntu/Fedora/Rocky upstreams.
- Use `--short` to print only non-`OK` lines (`UPDATE`, `IDENTICAL`, `WARN`, `WAITING`, `UNKNOWN`, `ERROR`).
- **`IDENTICAL`** replaces `UPDATE` when FossTorrents bumps a version label without a new image. For every FossTorrents `UPDATE`, the checker downloads the new version's `.torrent` (the local filename with the version swapped, from `fosstorrents.com/files/download.php?file=…`) and compares its info hash with the local `.torrent`'s. A match means the image is byte-for-byte the same (first seen with Bazzite 45.20261216 → 45.20261217 on 2026-12-17), so there is nothing new to download or re-add in qBittorrent; the detail line names the file to swap in to clear the row. If the new `.torrent` can't be fetched or parsed, the row stays `UPDATE`. Official sources are never checked this way. The summary line counts these as `N identical`, and the run log records them as `identical`.
- Use `--quiet` for minimal output (no progress meter; prints a one-line issue summary plus non-OK lines, or one OK summary line).
- Use `--no-progress` to hide per-check `Checking...` and progress status lines while keeping normal output formatting.
- Use `--json` for machine-readable output (compatible with `--short` filtering). The payload is a top-level object `{"results": [...], "removal_candidates": [...]}` — `results` is the per-check list, `removal_candidates` is the REMOVE list for torrents in your directory that should be pruned.
- Use `--list-checks` to print the checks that would run and exit. It runs fully locally with no upstream fetches: Ubuntu series are discovered from local torrent filenames and Rocky majors come from the built-in EOL fallback, so the listed checks are derived without any network access.
- Use `--timings` to print a timing summary to `stderr`, including total run time, fetch/cache counters, and the slowest checks. `FETCH` rows show successful HTTP requests; `RETRY` rows show failed attempts that triggered a retry (e.g. timeouts) — only present when retries occurred. `FAIL` rows show a fetch that exhausted its attempts on a network error (timeout/connection/TLS), with the final attempt's duration and exception class — the only trace when `retries=0` and a resolver silently falls through to a fallback mirror (e.g. a 3s Princeton timeout before AARNet answers); only present when such a failure occurred. A `FETCH`/`RETRY` row is suffixed `[prewarm]` when the URL belongs to the shared prewarm step (see below) rather than an individual check. The `retries=N` counter in the header is also only shown when non-zero. `total=` is the same wall-clock measurement (rounded once to 3 decimals) as the run-log's `wall_s`, so the two always agree exactly.
- With `--timings-phases` (or `--timings-all`), the `prewarm_shared` `PHASE` row is followed by `prewarm_shared:wave1` and `prewarm_shared:wave2`, breaking out how much of the phase was the parallel fixed-URL fan-out (wave 1) versus the per-series Ubuntu release pages that only start once wave 1 resolves `ubuntu_supported_series()` (wave 2) — useful for telling which half is behind an unusually slow prewarm.
- Use `--timings-top <N>` with `--timings` to control how many per-check timing rows are shown.
- Use `--timings-all` with `--timings` to print timing rows for every check.
- Use `--self-test` to run the local unittest suite and exit.
- Use `--timeout <seconds>` to raise/lower HTTP fetch timeout (timeouts are retried with short backoff).
- Use `--jobs <N>` to control how many upstream checks run concurrently (default: 32).
- Use `--tune-jobs` to benchmark a range of `--jobs` values and print a timing table; use `--tune-reps <N>` to control repetitions per value (default: 2). Each rep uses a fresh throwaway cache so results reflect cold-fetch performance, not warm-cache speed. Child reps always run with `--no-log` forced, regardless of the parent invocation's flags — benchmark repetitions aren't real freshness runs and must never land in the operational run-log history.
- Use `--cache-file <PATH>` to override the on-disk cache file location (default: `.torrent_freshness_cache.json` next to the script). Useful for isolated runs or scripted testing.
- Use `--no-log` to skip appending this run to the run log (`.torrent_freshness_runs.jsonl` next to the script). The log is written automatically after every normal run; use `--no-log` for test/scripted invocations where history should not accumulate.
- Use `--refresh` to clear artifact/page cache entries before running. Lifecycle API entries are preserved because EOL data changes slowly and `endoflife.date` can be slow.
- Use `--debug-rescuezilla` to print Rescuezilla scrape diagnostics.
- Use `--debug-foss` to print FOSS/official source-resolution diagnostics to stderr for Pop!_OS and FreeBSD checks.
- Set `TF_INFLIGHT_DEBUG=1` to print each URL that triggers an HTTP-level inflight wait. Useful for diagnosing shared-URL fanout when adding/removing checks; per-URL inflight counts should generally stay at zero (see the prewarm note below).
- Use `--strict-foss` to disable relaxed FOSS fallbacks. For Pop!_OS, requires variant revision discovery; does not treat major-release-only matches as OK.
- Use `--activity-stale-days <days>` to override upstream-activity stale detection thresholds for all checks (`0` disables activity-stale warnings).
- Unknown upstreams include source URL details when available.
- HTTP fetches are cached per run (URL+timeout) in memory; directory listings and slowly-changing pages are also cached on disk for 30 minutes (use `--refresh` to force a cold artifact/page fetch). Lifecycle API responses use a separate 7-day cache and stale fallback.
- High-fanout shared upstream URLs are pre-fetched in parallel before per-check dispatch (Ubuntu meta-release feeds, FOSS Torrents Pop!_OS/Rescuezilla pages, Fedora `torrents.json`, Proxmox/Solus/Manjaro/MX consolidated pages, LibreOffice and Linux Mint mirror roots). A second wave prewarms the supported Ubuntu series' release pages on `releases.ubuntu.com` (resolved dynamically from cached meta-release). Avoids worker-pool starvation while these are first fetched.
- Hosts that fail repeatedly (3 network failures within 5 minutes) are quarantined for 30 minutes — subsequent fetches to that host short-circuit instead of waiting for timeout, falling back to stale disk-cache values where available.
- A network failure (timeout, connection error, chunked-encoding error, TLS) is also remembered per `(url, timeout)` for `HTTP_TEXT_FAILED_TTL_SECONDS` (120s) within the run. Inflight dedup only covers concurrent callers; without this, a failed fetch was forgotten the moment it finished, so each later caller of the same URL (e.g. the Ubuntu Desktop and Live Server checks after a failed `releases.ubuntu.com/<series>/` prewarm) paid its own full timeout in sequence (2026-10-22: three timeouts of 24.3s, 9.5s and 8.1s on 26.04, wall 51s vs the usual ~3s). Later callers, including ones waiting on an inflight fetch that fails, now re-raise the same error immediately and take their existing fallback (e.g. the Ubuntu mirror). The expiry is stamped when the failure is recorded; a cached success always takes precedence over a memoized failure; HTTP status errors (4xx/5xx, 429) are not memoized; a repeat served from the memo does not count as a new failure for host quarantine. State is process-local, so the next run retries normally. The `[prewarm]` tag on `FAIL` rows is URL-based, so worker retries to a prewarmed URL carry it too.
- `releases.ubuntu.com` series pages use a short primary timeout (`UBUNTU_RELEASES_TIMEOUT`, a `(connect, read)` pair of `(1.5, 3)`s — a bare 3s is applied to the connect and to each read wait separately, so a stalled request still took 4-8s on 2026-10-22; healthy connects take ~0.03s) with the `mirrors.edge.kernel.org` fallback, like the Debian/Mint/Mageia primaries; the wave-2 prewarm now goes through `ubuntu_release_page_text` so it shares the workers' cache and failure-memo key (timeout is part of that key). After 2026-10-22 12:21, where all three series pages stalled for 8.2s in parallel (10.4s wall). The `mirrors.edge.kernel.org` fallback uses the same timeout (at 12:28 that mirror was also unreachable and its default 8s wait kept wave 2 near 9s). If both sources fail with nothing cached the check reports ERROR, never OK; a *stale* cached listing can still answer (`stale_on_error=True`), but the result is then marked `WARN` (not `OK`) with `upstream listing served from stale cache (<age>: <url>) after live fetch failed; not verified against current upstream`, so the summary no longer says `all up to date`. UPDATE/other statuses keep their status and gain the same note. The disk cache persists across runs and the stale fallback has no age cap, so the age in the note is the thing to watch.
- Results include a compact `src` column: `OFF`, `FOSS`.
- Normal (non-`--quiet`) output includes an `expires` column when lifecycle policy data is available for a check.
- Stale detector: all checks track upstream activity over time. If upstream values stop changing beyond policy thresholds, checks raise `UNKNOWN` with a likely-unmaintained/layout-changed warning. (Arch/EndeavourOS/Manjaro also keep date-based stale heuristics.)
- Ubuntu checks target LTS series within standard 5-year support plus the latest interim within standard 9-month support, derived from Ubuntu `meta-release` feeds (with local-series fallback if feeds are unavailable). Besides `meta-release` and `meta-release-lts`, the released (`Supported: 1`) entries of `meta-release-development` are also read, because Canonical sometimes never adds a shipped interim to `meta-release` (26.10 "stonking", released 2026-10-15, only ever appeared there). Unreleased series in that feed are ignored, and if it can't be fetched with no cached copy it is skipped with a warning rather than failing the run. As a backstop, an **`Ubuntu Release Feeds`** row compares the newest released series in the feeds with the series folders on `releases.ubuntu.com` (kernel.org mirror fallback): it is OK when they agree and **WARN**s when a newer folder holds final amd64 Desktop/Live Server `.iso.torrent`s that no feed lists (beta torrents, named `ubuntu-NN.NN-beta-...`, don't count). Only folders newer than the feeds' latest are opened, so a normal run costs one extra index fetch. Included in full runs and `--only ubuntu`. The feed fetch is resilient to transient network/DNS failures: it retries up to 3 times (clearing any failure remembered from the prewarm, which fetches without retries), and if it still can't refresh, it falls back to the expired cached copy with a stderr warning instead of aborting the run. A cold cache with no network still fails, as there's nothing to fall back to.
- AlmaLinux checks use the official repo (`repo.almalinux.org`) first, with the official ISO index as fallback metadata.
- MX Linux checks use `mxlinux.org/torrent-files/`.
- Bazzite tracks all 10 official edition/GPU/form-factor variants (Desktop + Deck-handheld, each ×plain/Nvidia/Nvidia-open, GNOME or KDE) via FossTorrents (`fosstorrents.com/distributions/bazzite/`) — each edition builds independently and can genuinely sit on a different version at once (confirmed live: one edition lagged the rest by a build), so each check parses its own isolated `<h3>` label rather than a single shared version. (FossTorrents moved the Nvidia Deck builds under a "Home Theater - Nvidia Stable" heading around 2026-11-23 while the filenames stayed `deck-nvidia-*`; the two Deck Nvidia checks accept either heading. From 45.20261123 the filenames and payloads also gained a `-live` infix, e.g. `bazzite-45.20261123-stable-live-amd64.iso.torrent`; the local-file match accepts both shapes.) The downloaded `.torrent` filename embeds the version even though the torrent's own payload name doesn't (always e.g. `bazzite-stable-amd64.iso` regardless of build) — delete the old torrent+payload before adding a new version like usual, or the on-disk filename collides. No official checksum exists for Bazzite (OSTree/bootc builds don't publish a SHA256SUMS-style file), so these always show `SKIP` in `torrent_verify.py`.
- KaOS (`KaOS x86_64`) tracks the current `YYYY.MM`-versioned ISO via FossTorrents (`fosstorrents.com/distributions/kaos/`) — KaOS's own site has no torrent/magnet at all. Checksum verification scrapes the SHA256 embedded directly in KaOS's own download page (`kaosx.us/download/`), since there's no separate checksum file.
- CachyOS checks (`CachyOS Desktop`) track the official date-stamped (`YYMMDD`) ISO builds scraped from `cachyos.org/download/`; the actual `.torrent` file is served by CachyOS's own torrent host with a multi-tracker/multi-mirror webseed setup. The `Handheld` edition was tried and dropped the same day (2026-09-30) — its torrent's piece hashes turned out stale relative to the current origin ISO (confirmed via direct HTTP fetch matching the official checksum exactly, while every torrent-sourced copy MISMATCHED), and with an essentially dead swarm (0 seeds) there's no path to a corrected torrent without the host regenerating it.
- FreeBSD checks track the latest `amd64` `RELEASE` ISO torrent from the official FreeBSD release index.
- NetBSD checks (`NetBSD amd64 ISO`, `NetBSD amd64 Install` tracking the `-install.img.gz` USB/memory-stick installer image, and `NetBSD amd64 DVD` tracking the `-dvd.iso` full-sets image) use the official NetBSD ISO index; all three compare against the same release version.
- Several checks prefer an official/faster source over `mirrors.kernel.org` / `mirrors.edge.kernel.org`, which is configured as a last-resort fallback only (not removed) rather than tried first — that mirror family shows recurring multi-second latency spikes that don't raise an error, so a same-priority resolver never falls through to a faster source on a slow-but-successful response. Order: Debian netinst tries `cdimage.debian.org` first; Linux Mint and LMDE try a Princeton mirror then AARNet; Mageia tries the Princeton mirror; Qubes tries `ftp.qubes-os.org`; Ubuntu's per-series page check (and its prewarm) tries `releases.ubuntu.com`. Debian's primary (`cdimage.debian.org`, aliased to a single mirror rather than DNS-round-robined) has shown the same slow-but-successful pattern on its own account, so it additionally gets a short explicit timeout (`DEBIAN_PRIMARY_TIMEOUT_SECONDS`, 3s) — a plain error-only fallback can't catch a response that eventually succeeds, so the short timeout turns a slow 200 into a fallback-triggering failure instead of eating its full latency. Linux Mint/LMDE's Princeton primary gets the same treatment (`LINUXMINT_PRIMARY_TIMEOUT_SECONDS`, 3s) after a 2026-10-14 stall (three consecutive 8s timeouts, 28.8s wall); the Mint prewarm now runs through the real resolver (short timeout, AARNet fallback, memoized) so workers don't repay a failed prewarm fetch. LMDE is prewarmed the same way (it was the one Princeton chain left in the worker phase — on 2026-10-16 a Princeton `ConnectTimeout` on Mint, Mageia and LMDE cost an 8.1s wall, 3.3s of it LMDE alone after the prewarm). Mageia's Princeton primary got the same treatment (`MAGEIA_PRIMARY_TIMEOUT_SECONDS`, 3s, memoized resolver warmed by the prewarm) after a second Princeton stall at 2026-10-14 11:26 (18.5s prewarm: 8s timeout + 2s backoff + 8s retry). Generically, prewarm fetches now use `retries=0` — a failed prewarm is swallowed and the real consumer fetches again, so an in-prewarm retry only stretched wave 1.
- Haiku checks dynamically discover the latest R1 beta from a mirror's directory listing (the official `haiku-release.cdn.haiku-os.org` CDN doesn't support listing) — OSU OSL (`ftp.osuosl.org/pub/haiku/`) first, ~3x faster than AARNet from the US east coast (~0.2-0.4s vs ~0.72s per request, measured 2026-11-29), with AARNet as the fallback (`HAIKU_MIRRORS`). The primary gets the same short explicit timeout as the other primaries (`HAIKU_PRIMARY_TIMEOUT_SECONDS`, 3s), and a mirror that errors, lists no betas, or hasn't synced the `.torrent` yet falls through to the next. (`mirror.rit.edu` is closer still but its HTTPS certificate doesn't match the hostname, so it's not used.) The x86_64 torrent must actually exist on the mirror for the discovered beta before an update is reported — so a new beta (e.g. beta5 → beta6) is caught automatically, with no code change required. Only the 64-bit `x86_64` build is tracked; the 32-bit `x86_gcc2h` hybrid build is out of scope under the 64-bit-only policy.
- Solus checks track the official Budgie, GNOME, Plasma, and Xfce release torrents from `downloads.getsol.us`.
- Linux Mint versions may be a bare major (`27`, as Mint 27 shipped on 2026-12-18, and `22` for 22.0) or `major.minor` (`22.3`); the series directory on the mirror, the local `.torrent` name, and the endoflife.date cycle all accept either form.
- Rocky Linux, AlmaLinux, Ubuntu, Debian, Fedora, Pop!_OS, and Rescuezilla checks include lifecycle-aware messaging: after support ends, missing upstream artifacts are reported as expected EOL behavior (Debian/Fedora/Rocky lifecycle dates refresh from online feeds with local fallback tables; Ubuntu-derived checks use Ubuntu support windows). NixOS, FreeBSD, NetBSD, Alpine, Mageia, Linux Mint, MX Linux, antiX, and Proxmox VE/Backup Server/Mail Gateway rows show the explicit end-of-life date published by endoflife.date (with offline fallback tables); that date drives the `expires:` column and the 90-day "Support expires" warning, and expired torrents of those distros are listed as removal candidates (FreeBSD supports the previous major alongside the current one, so an older release is kept until its own end-of-life date rather than being flagged as superseded). A release with no published end date (current Proxmox/NetBSD majors) shows no expiry. If endoflife.date cannot be reached on a run, the last good copy is used (or the built-in fallback tables if none is cached) and the run ends with one line, `NOTE: endoflife.date unreachable; expiry dates and removal candidates may be out of date (…)`; it is added as `lifecycle_note` in `--json` output, and it never changes a row's status or the exit code. Policy: a torrent is kept for as long as it is still supported; fallback tables hold current cycles only.
- Rocky Linux checks dynamically discover supported major versions from the endoflife.date API (with hardcoded fallback); a new major version appears automatically as `UNKNOWN` once it is listed as supported, with no code changes required. Older supported majors (8 and 9) are checked while a torrent for them is in the folder. Rocky 8 torrents are named `…-dvd1.torrent` and Rocky 9 `…-dvd.torrent`. Rocky 10.x torrents are matched as either `…-dvd1.torrent` (10.0–10.2) or `…-dvd.torrent` (10.3 onward, when Rocky dropped the `1`; the payload ISO is still `dvd1`).
- LibreOffice checks track the latest Windows x86-64 MSI torrent using the OSUOSL mirror as the primary source, falling back to the official LibreOffice stable index if the mirror is unavailable.
- Clonezilla (`Clonezilla Live amd64`) compares against the latest version that actually has a **torrent** — scraped from FossTorrents (`/softwares/clonezilla/`), since clonezilla.org and SourceForge no longer publish `.torrent` files. So `UPDATE` only fires when a grabbable torrent exists. The official stable version from `clonezilla.org/downloads.php` is fetched only to annotate the detail when a release is out but its torrent is still pending at the provider (e.g. *"official 3.3.2-31 released; torrent provider still at 3.3.1-35 (pending)"*).
- EndeavourOS checks use the `mirror.moson.org/endeavouros/iso/` directory listing (a community mirror in the official mirror list).
- Arch Linux checks use `geo.mirror.pkgbuild.com/iso/latest/`, Arch's official GeoDNS-routed mirror network.
- Raspberry Pi OS checks use the `_latest` redirect endpoints (e.g. `downloads.raspberrypi.com/raspios_arm64_latest`); a single HEAD request returns the latest image filename in the `Location` header. For `torrent_verify`, the checksum URL is constructed from the image filename date; if that 404s, the resolver retries with the next calendar day as the directory name (RPi has published images dated one day before the release directory was created).
- Fedora checks fetch the static `torrents.json` manifest from `torrent.fedoraproject.org` rather than the server-rendered HTML index — the JSON file is much faster under concurrent load. If that host is unreachable (it has failed TLS/connection resets while `fedoraproject.org` stayed up), the check falls back to the per-release page `fedoraproject.org/torrents/<N>/` (newest candidate major first), and only then to the stale cached manifest.
- FossTorrents-sourced checks (Pop!_OS, Rescuezilla, Zorin OS Core, Alpine Standard, TrueNAS SCALE, SystemRescue, Clonezilla) scrape `fosstorrents.com`. These distros either don't publish official torrents or have shifted to community-maintained ones; results are tagged `src: FOSS`. (Clonezilla's specifics are noted separately above.)
- NixOS checks use the community `AnimMouse/NixOS-ISO-Torrents` GitHub latest-release redirect, falling back to the releases Atom feed if needed (web-seeded by NixOS mirrors); nixos.org itself only offers HTTP downloads.
- Slackware (`Slackware 64-bit`) has no official torrents past 14.2; the check resolves the community `slackware64-X.Y-install-dvd.torrent` from the Slackware UK seedbox root page (`seedbox.slackware.uk`). 64-bit only (32-bit `slackware-*` is excluded by policy). The seedbox is a single host with no known alternate and sometimes stalls outright (2026-10-14: 13–82s time-to-first-byte across five curl probes; the check took 14.2s via 8s timeout + backoff + retry), so the check uses a 5s timeout (`SLACKWARE_TIMEOUT_SECONDS`), no retry, and `stale_on_error` — a stall serves the last cached listing (new Slackware releases are years apart) instead of blocking the run. With no cached listing at all a stall still surfaces as an error.
- KDE neon User resolves from `files.kde.org/neon/images/desk/user/current/`. KDE renamed `images/desktop/` to `images/desk/` (and `neon-user-desktop-*` to `neon-user-desk-*`) by 2026-10-16 — the old path now 404s and showed up as UNKNOWN. The check and `torrent_verify.py` accept the `neon-user-`, `neon-user-desktop-` and `neon-user-desk-` spellings so payloads downloaded under an earlier name still match locally.
- Proxmox checks cover Virtual Environment (VE), Backup Server, Mail Gateway, and Datacenter Manager. Backup Server, Mail Gateway, and Datacenter Manager are scraped from a single shared fetch of `proxmox.com/en/downloads`. VE uses its own dedicated `proxmox.com/en/downloads/proxmox-virtual-environment/iso` page instead: the shared page's "Latest Releases" section shows only one card per product (the most-recently-updated ISO), so once Proxmox VE shipped an arm64 build, a newer arm64 release bumped the amd64 entry out of that shared page entirely. The VE-specific page lists every ISO variant (all past majors, both current arches), so the amd64 regex keeps matching regardless of which arch was updated more recently.
- Rescuezilla includes up to three kinds of checks: `Rescuezilla 64-bit` (current Ubuntu LTS codename policy — alerts if your torrent is on an older codename); `Rescuezilla 64-bit (codename)` (one per additional LTS codename found in your torrent directory, e.g. `(jammy)` — compares version only, no codename policy); and `Rescuezilla 64-bit Interim` (latest supported Ubuntu interim codename — automatically suppressed while no upstream interim build exists, re-enables when one appears).
- Rescuezilla stores last successful upstream values in a local cache file and reuses them when live pages are temporarily unparseable.
- Rescuezilla rows annotate the detail with the **Ubuntu base version** translated from the codename in the value (e.g. `...64bit.resolute` → `Ubuntu 26.04 base`), so you don't have to recall which codename maps to which release. Resolved dynamically from the meta-release codename→series map; omitted if it can't resolve.

Exit codes:
- `0`: all up to date, or only unknowns/waiting where upstream is unavailable or has no torrent yet
- `1`: error
- `2`: updates, identical relabels, or warnings available
- `130`: interrupted (Ctrl-C)

### Freshness Stats

Queries the run history written by `torrent_freshness.py` (`.torrent_freshness_runs.jsonl` next to the scripts) and prints a table with a summary row.

```bash
# Show the last 10 runs (default)
./torrent_freshness_stats.py

# Show the last 25 runs
./torrent_freshness_stats.py --last 25

# Show all runs
./torrent_freshness_stats.py --last 0

# Full runs only (exclude --only filtered runs)
./torrent_freshness_stats.py --full-only

# Show extended timing columns (fetch_calls, cache_hits, live_fetches, etc.)
./torrent_freshness_stats.py --timings

# Raw JSON output
./torrent_freshness_stats.py --json

# Include cache-dominated runs in the summary stats (see below; off by default)
./torrent_freshness_stats.py --include-cached

# Run the self-test suite
./torrent_freshness_stats.py --self-test
```

Notes:
- The log is appended automatically after every normal `torrent_freshness.py` run. Use `--no-log` to suppress logging for one-off or scripted invocations.
- The `wait` column counts `WAITING` results (a "known new upstream version, no torrent published for it yet" case; no check currently produces it). Older log entries predating this status show `-`.
- Timing columns (`--timings`) are only populated for runs that used `--timings`; they show `-` otherwise. The `retries` column shows the count of failed fetch attempts that were retried — `0` for a `--timings` run with no retries, `-` only for runs that didn't collect timings at all.
- The summary row reports wall-time min/median/avg/p95/max (3 decimals, matching `wall_s` and `TIMINGS total=`) over full runs (no `--only` filter); partial runs are counted separately.
- **Cache-dominated and unverifiable runs are excluded from the summary stats by default.** A run where `fetch_calls < disk_cache_hits` barely touched the network (e.g. `fetch_calls=3, disk_cache_hits=85`) — its wall time reflects a warm disk cache, not a real network sweep, so it shouldn't set a "fastest run" record. A run that predates timing-field collection entirely (no `fetch_calls`/`disk_cache_hits`) can't be classified either way, so it's excluded too rather than trusted by default. Both still print in the table and are counted in the `N cache-dominated` / `N pre-timing (unverifiable)` notes; pass `--include-cached` to fold them back into the stats (the old, unfiltered behavior).
- The `only` column appears automatically when any displayed run was a partial (`--only`) run.

### Ubuntu Batch Fetch

Companion to the freshness checker for the Ubuntu family specifically: plain Ubuntu Desktop/Live Server, plus the LTS-only flavors (Kubuntu, Xubuntu, Lubuntu, Ubuntu Studio, Ubuntu Budgie). When a new LTS lands, these checks tend to go UPDATE within days of each other; rather than paste-and-fetch each line one at a time, this runs just that family's checks and downloads every pending `.torrent` in one pass.

```bash
# Download every pending Ubuntu-family .torrent into the default torrent dir
./ubuntu_batch_fetch.py

# Show what would be downloaded without writing anything
./ubuntu_batch_fetch.py --dry-run

# Point at a different .torrent directory
./ubuntu_batch_fetch.py --torrent-dir /path/to/torrents
```

Each download URL is reconstructed the same way `torrent_freshness.py`'s own check builder derives it — base URL (`releases.ubuntu.com`/`torrent.ubuntu.com`) + series/codename + the exact filename pattern it matches upstream — not from `CheckResult.source`, which is only a display label (`Official`/`FOSS Torrents`), never a real URL. A check whose local copy already exists on disk is reported `EXIST` and left alone; anything this tool doesn't recognize as part of the Ubuntu family is reported `SKIP` with a non-zero exit code rather than silently ignored. Does not verify the downloaded ISO's checksum — run `torrent_verify.py` once the torrent client finishes the payload.

### Verify

Confirms a downloaded payload image/installer (ISO, `.img.xz`, `.msi`, `.qcow2`, …) is bit-for-bit the genuine release by comparing it against the project's **official** published checksum. Since the torrents come through third-party sources (FossTorrents, community mirrors/repos, SF mirrors), this independently proves the payload matches what the project itself published — not tampered or corrupted.

```bash
# Verify every torrent in the dir whose distro has a known checksum source
./torrent_verify.py

# Verify just one (substring match on the payload name)
./torrent_verify.py nixos

# Verify a union of payload-name substring matches
./torrent_verify.py truenas systemrescue

# Point at a different .torrent directory
./torrent_verify.py --torrent-dir /path/to/torrents

# Disable ANSI color (progress bar still shows on a terminal); also honored via NO_COLOR
./torrent_verify.py --no-color

# Also print the benign SKIP rows (no source / non-image), hidden by default — to audit coverage
./torrent_verify.py --show-skips

# Scripted/CI audits: opt into non-zero exit for specific categories (MISMATCH always fails)
./torrent_verify.py --fail-on-unsafe --fail-on-pending   # e.g. gate a sync job; NOSRC stays advisory

# Hash in-process even on Windows drives (the old, slower way)
./torrent_verify.py --hasher linux

# Machine-readable YAML (every row incl. SKIP) — for diffing/archiving runs
./torrent_verify.py --yaml > verify-$(date +%F).yaml

# Run the local test suite
python3 torrent_verify.py --self-test
```

Each result row (and the spinner) is prefixed with an `[x/y]` torrent counter — `x` is the current torrent, `y` the total selected — so progress is visible during a long sweep (hidden benign SKIPs leave a gap in the numbering, e.g. the block of `modarchive_*` sets). Rescuezilla rows append a dim `(Ubuntu <ver> base)` next to the filename, translated from the variant's Ubuntu codename (`...64bit.resolute` → `Ubuntu 26.04 base`) so you needn't recall the mapping. Verify is offline/dependency-free, so this uses a small hardcoded codename table (`UBUNTU_CODENAMES`) — add a line per new Ubuntu release; unknown codenames just get no annotation.

On a terminal it shows a **wget-style progress bar** (`[=====>    ]`) while each (multi-GB) image is hashed — an overall **batch percentage** on the left, the (truncated) filename, the bar filling as bytes are read, and a **per-file percentage** and **ETA** on the right. The ETA is derived from that file's own hashing rate (bytes hashed / time spent on it so far) rather than a sweep-wide average, since a huge DVD image and a small netinst can hash at very different effective speeds; it reads `--:--` until enough of the current file has been hashed to estimate a rate. The bar adapts to the terminal width. Once hashing finishes, the bar clears and the full filename prints with a green `✓` / red `✗`. `--no-color`/`NO_COLOR` drops the ANSI color but keeps the bar; **piping** the output removes the bar (and color) entirely. A **weak-hash** match (MD5/SHA1 — all Clonezilla and Slackware publish) gets a **yellow** `✓` and an explicit `[weak hash: detects corruption, not tampering]` note, so an OK on a weak hash never reads like a SHA256 guarantee.

Notes:
- Keys off the `.torrent` files (like the payload audit): it reads each torrent's `info.length`, finds the payload on disk, and only verifies a file that is **100% downloaded** (on-disk size == `info.length`) — so an in-progress download is reported `PENDING`, never falsely flagged as a mismatch.
- Statuses: **OK** (complete, hash matches), **MISMATCH** (complete but hash differs — *do not trust it*; the only status that sets exit code `1`), **UNSAFE** (hostile or corrupt torrent/payload, always shown, never silently skipped — path-traversal in `info.name`/a file path, a symlink or realpath-escaping payload, a non-regular-file payload such as a directory, a non-positive declared length, an on-disk file *larger* than its declared size, or an unparseable `.torrent`), **PENDING** (payload missing or still downloading), **SKIP** (no checksum source for this distro, or a non-image payload like the modarchive music sets), **NOSRC** (distro recognized but its checksum couldn't be fetched — e.g. a transient HTTP error). Benign **SKIP** rows are hidden from the per-item list (only counted in the summary) unless you pass `--show-skips` — when any are hidden, a dim hint under the summary reminds you they can be listed; **UNSAFE** rows are always printed.
- **Multi-file torrents** (Fedora/Rocky/Alma/Mageia/Qubes/Slackware wrap the real `.iso` in a directory) are handled: the tool reaches inside and verifies each disk image present on disk (AlmaLinux bundles boot+dvd+minimal — each is checked individually; ones you didn't download are silently skipped).
- **Path-traversal & symlink safe:** a hostile `.torrent` with a `..`/`.`/empty path segment, a leading separator, or a multi-file path segment containing one is refused (reported **UNSAFE**) *before* any filesystem path is built, reusing the payload audit's `is_unsafe_name`/`unsafe_files_path` guards. A *bare* embedded `/` in `info.name` (no traversal, not leading) is allowed — some official publishers use it cosmetically, e.g. Haiku's own torrents name themselves `Haiku R1/beta6 (x86_64)` — and for a multi-file torrent the on-disk directory is looked up with that `/` stripped, matching how qBittorrent/libtorrent actually lay it out on disk (confirmed against a real Haiku download: flattened to `Haiku R1beta6 (x86_64)`, not nested as `Haiku R1/beta6 (x86_64)/`). Additionally, a payload that is a **symlink** — or whose real path resolves outside the torrent dir — is refused before `stat`/hashing (`realpath`/`commonpath` check), so a safe-looking name can't point hashing at a file elsewhere.
- **Exit codes:** `0` normally; `1` on any **MISMATCH** (always); `130` if interrupted (Ctrl-C). Other categories are advisory by default but can be opted into for scripted/CI use: `--fail-on-unsafe`, `--fail-on-pending`, `--fail-on-nosrc`. NOSRC is left advisory by default because it's often a transient mirror/layout issue rather than a real problem.
- **Files on a Windows drive are hashed by Windows.** WSL2 reads `/mnt/c` and `/mnt/d` through a 9P file share capped around 80 MB/s here, cached or not, so for files on a drvfs mount (found in `/proc/mounts`) the tool runs `powershell.exe` (Windows PowerShell 5.1, always installed) to hash the file on the Windows side and send back only the digest. That has the same .NET hashing as `Get-FileHash`, in a loop that reports progress so the bar still moves. Measured 2026-12-05: 3 GiB ISOs uncached, 8.0 s vs 36.0 s with identical digests; three Mint ISOs end to end, 14.8 s vs 78.7 s. The path reaches PowerShell in an environment variable (via `WSLENV`), never spliced into the script, so odd filenames are safe. If PowerShell is missing or fails, one `note:` line goes to stderr and the file is hashed in-process instead; a failure there never turns into a MISMATCH by itself. `--hasher linux` always hashes in-process. The report's second line says which hasher the run will use and why, e.g. `hashing with Windows PowerShell (powershell.exe; D:\Downloads\Torrents is on a Windows drive)` or `hashing in Linux (Python hashlib; --hasher linux)`.
- **Checksum prefetch:** right after startup, the official checksums for every complete image are fetched in the background, 8 at a time, in the order the images will be verified, so each is usually ready before its image comes up. Downloads are cached for the run, so a checksum file shared by several images (e.g. Mint's one `sha256sum.txt` for three ISOs) is fetched once, even if two threads ask for it at the same moment; a failed fetch is shared too, so it's reported NOSRC for each image without re-trying per image.
- **Progress total:** the batch percentage counts only images that will actually be hashed. An image with no checksum source (SKIP, e.g. Bazzite) or an unreachable one (NOSRC) is dropped from the total as soon as its prefetched lookup comes back; before this the bar stalled at 72% on a full run, because 105 GiB of such images were counted.
- **Timing line:** the human report ends with how long the run took and how much was hashed, e.g. `took 4m 12s; hashed 371.00 GiB in 3m 50s (1.61 GiB/s)`. `--yaml` leaves it out so runs stay diffable.
- **Startup:** each `.torrent` is read once, 8 at a time (`READ_WORKERS` from the payload audit), and decoded once; the name filter, the batch-percentage size scan and the verify loop all reuse it. The size scan's stats also run 8 at a time. On 116 torrents this cut the time before the first hash from 2.34 s to 0.77 s (2026-12-05), with identical results.
- Only the OK/MISMATCH path hashes the file, so a full sweep reads only the ISOs it can actually check (the rest are matched by filename and skipped instantly). Hashing a multi-GB ISO takes a minute or two; use a name substring to target one.
- **Checksum sources** are a per-distro registry of `resolve_*` functions — add a function + one line in `RESOLVERS` to support a new distro. Currently covered (≈30 families):
  - **`SHA256SUMS`-style:** Debian, Ubuntu + all flavors (Kubuntu/Xubuntu/Lubuntu/Budgie/Studio), Linux Mint, LMDE, KDE neon, Kali, Pop!_OS, Alpine, antiX, MX, Manjaro, Solus, EndeavourOS (sha512), Raspberry Pi OS, LibreOffice, Proxmox (×4)
  - **`CHECKSUM`/tagged `SHA256 (file) = …`:** Fedora (Workstation/KDE/Server, ×arch), Rocky (including the build-stamped names used since 9.9/10.3, e.g. `Rocky-9.9-20261112.0-x86_64-dvd.iso`), AlmaLinux, FreeBSD, NetBSD (sha512), Haiku, Arch
  - **Signed/clearsigned:** Parrot (PGP clearsign, sha256 section)
  - **Direct `.sha256` file:** NixOS
  - **Special cases:** Qubes (`.DIGESTS`, hash picked by length), TrueNAS (bare hash, train codename in path), Zorin (hash scraped from a help-page table), 9front (sha256 in the dated release-announcement HTML), Clonezilla (SF RSS feed → **MD5** only; Slackware → **MD5** only — both projects publish nothing stronger; the algorithm is always printed so it's never silently weaker than you think)
  - **Genuinely unverifiable (reported SKIP):** the modarchive music collections, the `special-bulletin` video, and assorted `.zip` oddments — no upstream checksum exists.
- **`--yaml`** emits a machine-readable document (a `summary` mapping + a `results` block sequence with `name`/`status`/`detail` for *every* row, SKIP included) for diffing or archiving runs. Dependency-free — hand-rolled, since the stdlib has no YAML writer and these tools carry no third-party deps. No spinner/color in this mode; warnings and the exit code still apply (on stderr, so stdout stays pure YAML).
- Verifies against the strongest hash each project *officially publishes* and prints which (`sha256`/`sha512`/`md5`), e.g. `sha256 matches official (https://...)`. Each complete image's size is shown in bright white right after its name on the line above (e.g. `✓ ubuntu-22.04.5-desktop-amd64.iso  4.44 GiB`), so an **OK** row shows what was actually verified without cross-referencing the file listing; `--yaml` carries it as an exact `size_bytes` field. SourceForge-hosted sums (MX/antiX) need a *non-browser* UA — a browser UA trips SF's Cloudflare. The only thing that defends against a compromised source-of-truth (bad ISO + bad hash from the same host) is a **signed** checksum; everything else trusts the project's published hash.

### Seed Audit

A monthly demand check: lists torrents with **low share ratio** that have been seeding long enough that the lack of demand is meaningful — so dead-weight torrents nobody pulls can be pruned. Reads live numbers from qBittorrent's **Web API** when a login is set up, otherwise qBittorrent's on-disk `.fastresume` files (`total_uploaded`, `total_downloaded`, `added_time`). Either way it only reads; the report is the same.

```bash
# Default: ratio < 0.1, 30-day threshold, qBittorrent BT_backup under the Windows profile
./torrent_seed_audit.py

# Show every matching torrent regardless of age (recent ones tagged)
./torrent_seed_audit.py --all

# Tighten/loosen the ratio bar, or add an absolute "served almost nothing" floor (OR)
./torrent_seed_audit.py --min-ratio 0.05
./torrent_seed_audit.py --min-upload 10MiB    # bare number = MiB; suffixes: 500KB, 2G, 1024B

# Choose the source: auto (default: API if set up, else files), api (fail if unavailable), files
./torrent_seed_audit.py --source files

# Tune the age threshold / point at a different backup dir
./torrent_seed_audit.py --min-age-days 45 --backup-dir /path/to/BT_backup

# Run the local test suite
python3 torrent_seed_audit.py --self-test
```

**Web API setup** (once): in qBittorrent, *Tools → Options → Web UI*, tick *Web User Interface*, keep port 8080, set a username and a strong password. Then, in your own terminal, create the login file (it lives outside the repo, readable only by you):

```bash
mkdir -p ~/.config/qbittorrent-audit
install -m 600 /dev/null ~/.config/qbittorrent-audit/credentials
vim ~/.config/qbittorrent-audit/credentials
```

```ini
[webui]
username = your-webui-username
password = your-webui-password
# url = http://host:8080   (optional; default is the Windows host: 127.0.0.1 in mirrored networking, else WSL's default route)
```

Each run asks `wslinfo --networking-mode` how WSL is networked. In **mirrored** mode (`networkingMode=mirrored` in `.wslconfig`) WSL shares Windows' loopback, so the Web UI is reached at `127.0.0.1:8080`; the default gateway there is the LAN router, not Windows. Under the default **NAT** mode (or when `wslinfo` is missing), Windows is WSL's default gateway (e.g. `172.20.64.1`; it can change between reboots, so it's looked up each run), and qBittorrent's Web UI answers there without any firewall change; `localhost` does not reach it. The script logs in, lists the torrents, and logs out: it never changes anything. Works with qBittorrent 4.x (login answers `200 Ok.`) and 5.x (tested on 5.3.1, which answers `204` with a `QBT_SID_<port>` cookie). Tests never use the real login file or reach the real qBittorrent. A line on stderr says which source each run used. The Web UI itself is *not* read-only (anyone with the password can control qBittorrent), so keep the password strong and don't expose port 8080 beyond this PC. How depends on the networking mode:

- **Mirrored:** set the Web UI's *IP address* to `127.0.0.1` (the default `*` listens on every interface). WSL shares Windows' loopback, so the script still connects, while the PC's LAN address refuses port 8080 (checked on this PC: after the change only `127.0.0.1:8080` was listening). No firewall rule is needed. The rule below can stay as a backstop in case the address is ever set back to `*`.
- **NAT:** WSL can't reach a loopback-only Web UI, so leave the address at `*`. qBittorrent's own firewall rule (created by Windows' "allow access" prompt) opens every port on Private and Public networks, so on this PC the home network was able to reach the login page. A block rule on the physical adapter stops that without affecting WSL, which arrives through its own virtual adapter (block rules beat allow rules; admin PowerShell):

```powershell
New-NetFirewallRule -DisplayName "qBittorrent Web UI - block LAN" -Direction Inbound -Protocol TCP -LocalPort 8080 -InterfaceAlias "Ethernet 3" -Action Block
# undo: Remove-NetFirewallRule -DisplayName "qBittorrent Web UI - block LAN"
```

In NAT mode, binding the Web UI to WSL's gateway address instead is fragile: that address can change between reboots and may not exist yet when qBittorrent starts. Keep *Use UPnP / NAT-PMP to forward the port from my router* off in the Web UI options so 8080 is never opened to the internet.

Notes:
- A freshly-added torrent legitimately has ratio 0; `--min-age-days` (default 30) is what separates "give it time" from "nobody wants it."
- `--min-ratio <R>` (default 0.1) is the primary, **size-aware** bar: ratio = uploaded ÷ the larger of downloaded and the payload size, so it's fair to a 4 GB ISO and a 350 MB one alike (a torrent that served <10% of one copy in a month is dead weight regardless of size). Using the larger of the two matters for torrents filled outside BitTorrent (direct download + **Force recheck**, e.g. when the swarm or webseeds are stalled): qBittorrent records ~0 downloaded for those, which would otherwise make any upload an infinite ratio that never gets flagged. For normal torrents downloaded ≈ size, so nothing changes. Set `0` to disable and rely only on `--min-upload`.
- `--min-upload <SIZE>` (default 0 = only literally-zero-upload torrents) is an optional **absolute** floor, combined as OR: also flag anything that uploaded *at most* that much. Accepts a bare number (MiB) or a suffixed size: `10MiB`, `500KB`, `2G`, `1024B` (`*iB`/bare-letter = binary 1024ⁿ, `*B` = decimal 1000ⁿ). Each flagged row shows its ratio, uploaded amount, and payload size (e.g. `ratio 0.001 | 2.1 MiB up / 3.5 GiB`) — so the upload reads in context of how big the torrent is. Each column is only as wide as its widest entry in that report. The size comes from the paired `.torrent`'s `info` (single-file `length`, or the sum of `files` lengths).
- Names are resolved from each torrent's paired `.torrent` (`info.name`), falling back to qBittorrent's `qBt-name`. Reuses the payload-audit bencode decoder, so truncated/odd resume files are counted as parse errors rather than crashing.
- With no `--backup-dir`, the files source finds `BT_backup` by globbing `/mnt/c/Users/*/AppData/Local/qBittorrent/BT_backup`, so no Windows username is hardcoded. It stops with an error if there's no match, or if several Windows accounts have one; pass `--backup-dir` then. The API source never looks.
- `BT_backup` lives on the Windows C: drive, which WSL reaches through a file share where every file open costs a few milliseconds, so the two files per torrent are read by 8 threads at once and then decoded in order (identical results; ~0.6 s instead of ~2.5 s for 116 torrents).
- Read-only and advisory: it never changes qBittorrent or touches torrents/payloads, and always exits `0` (1 if the backup dir is missing or can't be auto-detected for the files source, or `--source api` can't use the API; 130 on Ctrl-C). Removal is a manual decision.
- **With the files source, counts reflect qBittorrent's last `.fastresume` flush, not live state.** qBittorrent only persists resume data on completion, add/pause/state-change, exit, and a periodic timer (default ~60 min) — so a *recently active* torrent can read low/zero here while the running client shows real upload (e.g. a just-completed seed: the file was flushed at completion with the full download but ~0 upload, and the seeding-phase uploads aren't on disk until the next save). This never affects the tool's purpose — a 30-day-old torrent has been flushed many times and reads accurately, and the grace period already excuses fresh ones — but don't be alarmed by a 0 on something you just finished; re-run after the next flush, or use the Web API source, which has no lag.

### Payload Audit

Cross-checks a torrent directory for pairing issues — `.torrent` files whose payload is missing on disk, and payload files or directories that have no matching `.torrent`. Pairing is established by parsing each `.torrent`'s bencoded `name` field, not by filename (a `.torrent` filename isn't always identical to its content name).

```bash
# Default: /mnt/d/Downloads/Torrents
./torrent_payload_audit.py

# Custom directory
./torrent_payload_audit.py /some/other/dir
```

Notes:
- Uses a small recursive bencode decoder; no third-party deps.
- Detects payload type mismatches: a single-file torrent whose payload is a directory, or a multi-file torrent whose payload is a file, is flagged.
- Rejects torrents whose bencoded `name` would escape the audit directory (`..`/`.`/empty path segment, a leading `/`, `\\` anywhere, Windows drive letter). These are reported as parse failures, never as missing payloads. A bare embedded `/` (no traversal, not leading) is allowed — some official publishers use it cosmetically, e.g. Haiku's own torrents name themselves `Haiku R1/beta6 (x86_64)` — and the on-disk lookup strips it, matching how qBittorrent/libtorrent actually lay the payload out on disk (confirmed empirically: flattened to `Haiku R1beta6 (x86_64)`, not nested).
- Refuses to follow symlinked payloads: if the torrent name resolves through a symlink (even one that points to a legitimate file or directory inside the audit dir, or is dangling), it's reported in a separate `SYMLINK PAYLOAD` section rather than treated as a valid pairing or a missing payload.
- The torrent directory is on a Windows drive, which WSL reaches through a file share where every open or `stat` costs a few milliseconds, so the `.torrent` files are parsed and their payloads checked by 8 threads at once, with one `lstat` per payload (instead of separate symlink/exists/file-or-dir checks); the report is assembled in sorted order, so it is identical to a one-at-a-time pass (~0.5 s instead of ~1.9 s for 116 torrents).
- Orphan-directory size walks are capped at 5 seconds (`DIR_SIZE_TIMEOUT_SECONDS`); huge unpacked trees print their partial size with a `walk truncated` marker instead of stalling the audit.
- Ignores noise entries when computing orphan payloads: dotfiles (e.g. `.torrent_freshness_cache.json`, `.DS_Store`), `__pycache__/`, qBittorrent partials (`*.!qB`), fastresume metadata (`*.fastresume`), generic `*.part` / `*.tmp` files, and the audit script itself. Dropping the script into the audited directory is safe.
- Exit codes: `0` if all paired, `1` if anything is unpaired, mis-typed, or fails to parse, `2` for argument errors, `130` if interrupted (Ctrl-C).

### Sizes

Lists the total payload size of every `.torrent` in a directory, largest first, with a `TOTAL` line. Sizes come from each torrent's bencoded `info` (single-file `length`, or the sum of `files` lengths) — the payload, not the `.torrent` file itself. Binary units (GiB).

```bash
# Default: /mnt/d/Downloads/Torrents
./torrent_sizes.py

# Custom directory
./torrent_sizes.py /some/other/dir

# Run the local test suite
python3 -m unittest test_torrent_sizes -v
```

Notes:
- Reuses the payload-audit bencode decoder; no third-party deps.
- Reads the `.torrent` files with 8 threads (the Windows-drive file share is slow per file): ~0.47 s instead of ~0.87 s for 116; the rest is decoding, which threads can't speed up.
- Torrents that fail to parse are listed on stderr (excluded from the total) and the exit code is `1`; `2` for argument errors, `130` if interrupted.

### Official Probe

A monthly review of the projects whose torrents we get from **FOSS Torrents** (Alpine, Bazzite, Clonezilla, KaOS, Pop!_OS, Rescuezilla, SystemRescue, TrueNAS, Zorin OS): has any of them started publishing its own torrent? A project-run torrent would be a better source than the aggregator (no listing lag, no stalled webseeds), but nothing in the freshness checker notices that on its own, since it only reads FOSS Torrents.

```bash
# Probe all nine projects (about 3 seconds)
./torrent_official_probe.py

# Only some projects (case-insensitive substring match on the name)
./torrent_official_probe.py alpine zorin

# Exit 1 if any project now links an official torrent (for scripting)
./torrent_official_probe.py --fail-on-found

# Run the local test suite
python3 torrent_official_probe.py --self-test
```

Notes:
- For each project it fetches the project's own download page(s) and static mirror listing(s) and looks for `<a href>` targets that are `.torrent` files or `magnet:` links. Links pointing at `fosstorrents.com` are ignored (that is the source we already use), and SourceForge is deliberately not probed.
- Output is one `NONE` / `FOUND` / `ERROR` line per project, then a summary line (`OK | 9 project(s) | no official torrent links found`). `FOUND` lists each link and the page it was on. `ERROR` means every page for that project failed to fetch; a single failed page among several only prints a `!` note.
- **Static HTML only.** A link added by JavaScript is invisible to it, so a page smaller than 12,000 bytes is reported with a `~ thin page` note (currently Rescuezilla and SystemRescue) because a missing link there is weaker evidence. `NONE` means "none found", not "none exist".
- The project/URL list lives in `PROJECTS` at the top of the script; add a project there when a new distro is sourced from FOSS Torrents. Read-only (GET requests only) and exits `0` unless `--fail-on-found` is given (2 if a filter matches no project, 130 on Ctrl-C).
- A `FOUND` is a prompt to look, not an automatic switch: check the link is really the project's own, then change the checker's source for that distro.

## Graphics and games

### 3D Pipes Screensaver

Classic Windows 3D Pipes screensaver clone using pygame + PyOpenGL.

```bash
python3 pipes.py
./pipes.sh          # same, rendering on the GPU when under WSL (see WSL GPU Health Check)
```

Each pipe is drawn from its own vertex buffer, rebuilt only when it grows or changes (teapots are the exception: GLUT draws them). Shapes are plain triangles because WSL's `d3d12` driver is far slower with quads, quad strips and triangle fans (including GLU quadrics). On Linux with an X display, `pipes.py` sets `PYOPENGL_PLATFORM=glx` unless it is already set, so PyOpenGL finds pygame's context. Tests: `python3 -m unittest test_pipes`.

**Dependencies:** `pygame`, `numpy`, `PyOpenGL`, `PyOpenGL_accelerate` (optional, speeds up GL calls), GLUT (for teapot joints).

#### Keys

| Key | Action |
|-----|--------|
| `S` | Cycle shading: smooth → flat → wireframe |
| `E` | Toggle elbow joints (quarter-torus) vs ball joints |
| `ESC` | Quit |

#### Features

- True OpenGL 3D rendering — triangle-list cylinders, spheres and disks, hand-rolled quarter-torus elbows
- Single growing pipe at a time; old pipes stay visible until ~55% of the grid fills, then a smooth fade-to-black reset
- Slow camera orbit with periodic smooth fly-by animations
- **Elbow joints** (default, toggle with `E`): quarter-torus bends with a flanged collar and black bolts at each end
- **Ball joints** (`E` to toggle): sphere at every turn and end cap
- **Teapots** at turn joints (~3% chance): Utah teapot via GLUT
- **Gate valves** on straight joints (~4% chance): sphere body, flanged collars, tapered stem, spoked handwheel torus
- **Flange collars** on straight joints (~12% chance): annular collar with 6 black bolt shafts and heads

#### Tuning constants

Edit at the top of `pipes.py` before running:

| Constant         | Default | Description                                        |
|------------------|---------|----------------------------------------------------|
| `GRID`           | `11`    | Cells per axis (11³ volume)                        |
| `STEPS_PER_SEC`  | `7`     | Pipe growth speed                                  |
| `FILL_RESET`     | `0.55`  | Grid fill fraction that triggers a reset           |
| `RESET_PAUSE_MS` | `2200`  | Hold time (ms) before fade/clear                   |
| `PIPE_R`         | `0.30`  | Tube radius                                        |
| `BALL_R`         | `0.42`  | Ball-joint radius                                  |
| `ELBOW_BEND_R`   | `0.36`  | Quarter-torus major radius                         |
| `TEAPOT_CHANCE`  | `0.03`  | Probability of a teapot at a turn joint            |
| `VALVE_CHANCE`   | `0.04`  | Probability of a valve on a straight joint         |
| `FLANGE_CHANCE`  | `0.12`  | Probability of a flange collar on a straight joint |
| `CYL_SLICES`     | `14`    | Cylinder tessellation (reduce for speed)           |
| `TOR_ARC_SEG`    | `10`    | Steps along elbow arc (reduce for speed)           |
| `TOR_RING_SEG`   | `12`    | Steps around elbow tube (reduce for speed)         |

### WSL GPU Health Check

Checks whether OpenGL can reach the GPU under WSLg.

```bash
./gpu-health.sh     # exit 0 = GPU reachable, exit 1 = not
```

On this machine Mesa picks `llvmpipe` (software) by default, but `GALLIUM_DRIVER=d3d12` reaches the GPU (`D3D12 (AMD Radeon 780M Graphics)`). So the script decides pass/fail on the forced path, and run GL programs like this to use the GPU:

```bash
GALLIUM_DRIVER=d3d12 python3 some_gl_program.py
```

`pipes.sh` sets this for you.

What it checks:

1. **Kernel:** `/dev/dxg` is present. It also counts `dxgk ... Ioctl failed` kernel lines, but only as a note: they appear even when the GPU works.
2. **Device nodes:** `/dev/dri/card0` and `/dev/dri/renderD128`.
3. **WSLg userland:** `libd3d12.so`, Mesa's `d3d12_dri.so`, `DISPLAY` and `WAYLAND_DISPLAY`.
4. **OpenGL (GLX):** runs `glxinfo -B` with Mesa's default (a warning if it's `llvmpipe`, which is expected here) and with `GALLIUM_DRIVER=d3d12`. **This is the pass/fail check:** the forced run must report a d3d12 renderer with `Accelerated: yes`.
5. **EGL:** `eglinfo` with d3d12 forced should report the GPU.
6. **Vulkan (optional):** reported only; it stays on `llvmpipe` here.

Needs `glxinfo` (`mesa-utils`); `eglinfo` (`mesa-utils-extra`) and `vulkaninfo` are optional.

### Curses Maze

Terminal maze game with multiple generation algorithms and solvers.

```bash
python3 maze.py
```

**Dependencies:** `curses` (stdlib on Linux/Mac; `pip install windows-curses` on Windows).

#### Keys

| Key                        | Action                                        |
|----------------------------|-----------------------------------------------|
| `←→↑↓` / `WASD` / `HJKL`  | Move                                          |
| `SPACE`                    | Toggle autosolve (DFS / A\* / left-hand rule) |
| `[` `]`                    | Autosolve speed (slower / faster)             |
| `o`                        | Toggle optimal shortest-path overlay          |
| `n`                        | Flash next optimal step (hint)                |
| `g`                        | Toggle dead-end pruning overlay (`×`)         |
| `u`                        | Toggle ASCII / Unicode drawing                |
| `c`                        | Toggle colors                                 |
| `r`                        | Regenerate maze                               |
| `B`                        | Toggle build animation                        |
| `{` `}`                    | Build animation speed                         |
| `SPACE` (during build)     | Skip animation, finish immediately            |
| `P` (during build)         | Pause / resume build                          |
| `Backspace`                | Undo last step                                |
| `?`                        | Help screen                                   |
| `q` / `ESC`                | Quit                                          |

Footer shows `Opt` (optimal path length), `Rem` (steps remaining to exit), `Best` (your current best-case total), and `Δ` (excess over optimal). `↑Δ` appears when your remaining distance has been increasing for three consecutive moves.

#### Options

| Flag                    | Default        | Description                                     |
|-------------------------|----------------|-------------------------------------------------|
| `--algorithm`           | `dfs`          | Generation algorithm: `dfs`, `prim`, `kruskal` |
| `--solver`              | `dfs`          | Autosolve algorithm: `dfs`, `astar`, `left`     |
| `--charset`             | `ascii`        | Drawing charset: `ascii`, `unicode`             |
| `--seed N`              | random         | Fixed seed for reproducible mazes               |
| `--width W --height H`  | terminal-fit   | Fixed maze dimensions                           |
| `--build-anim`          | off            | Animate generation on startup                   |
| `--build-speed MS`      | `25`           | ms per carve step during build animation        |
| `--solve`               | off            | Start with optimal path overlay visible         |
| `--print`               | —              | Render once to stdout and exit (no curses)      |

#### Example

```bash
# Unicode, Prim's algorithm, A* solver, animated build
python3 maze.py --charset unicode --algorithm prim --solver astar --build-anim

# Fixed 30×15 maze with a seed, print to stdout
python3 maze.py --print --width 30 --height 15 --seed 42 --charset unicode
```

### Pixel Erase Demo (Permutation vs Deck-of-Cards)

`pixel_permutation_erase.py` demonstrates two ways to erase every pixel exactly once:

- `permutation` (default): low-RAM keyed Feistel permutation over a power-of-two domain (`O(1)` extra memory).
- `fisher-yates`: deck-of-cards shuffle of all pixel indices (`O(N)` memory).

#### Animate in a window

```bash
# Default (low-RAM permutation)
python pixel_permutation_erase.py --width 320 --height 180 --animate --scale 4 --pixels-per-frame 3000 --seed demo

# Deck-of-cards shuffle
python pixel_permutation_erase.py --width 320 --height 180 --animate --algorithm fisher-yates --scale 4 --pixels-per-frame 3000 --seed demo
```

#### Slow it down to compare algorithms visually

```bash
# Slower permutation wipe
python pixel_permutation_erase.py --width 320 --height 180 --animate --algorithm permutation --pixels-per-frame 300 --frame-delay-ms 25 --seed demo

# Slower deck-of-cards wipe
python pixel_permutation_erase.py --width 320 --height 180 --animate --algorithm fisher-yates --pixels-per-frame 300 --frame-delay-ms 25 --seed demo
```

Tips:
- Increase `--frame-delay-ms` for more pause per frame.
- Decrease `--pixels-per-frame` to reduce how much changes each frame.
- At completion, press any key or click once to close the window.

#### Verify full coverage (no duplicates)

```bash
python pixel_permutation_erase.py --width 32 --height 24 --algorithm permutation --seed test --verify
python pixel_permutation_erase.py --width 32 --height 24 --algorithm fisher-yates --seed test --verify
```

#### Speed note

On this machine (Python 3, `800x600`, 3 runs, `2026-02-27`), Fisher-Yates is faster in this implementation:

- `permutation`: ~1.59s average
- `fisher-yates`: ~0.37s average

So yes, your observation is correct here. The tradeoff is memory: Fisher-Yates is faster but allocates a full index array, while permutation uses constant extra RAM.

Note: The permutation path uses cycle-walking instead of rejection sampling — for each of the N pixels, the Feistel permutation is applied repeatedly until the result lands in `[0, N)`. This produces exactly N outputs with no wasted iterations, and is especially efficient for resolutions like `1920x1080` where the nearest power-of-two domain is nearly twice N. Default rounds bumped to 8 (matching FF3) for better visual mixing.

### Center Attractor

`center_attractor.py`: a point accelerates toward the centre of an 800×600 window, overshoots and swings back, drawing its path. Positions and speeds are whole numbers, so the motion eventually repeats exactly. The script finds the repeating loop (Floyd's cycle detection, sped up with Numba when available) and draws it once in a random bright colour, then waits for a key to start another run.

```bash
python3 center_attractor.py
```

Keys: `+` / `-` change drawing speed, `s` saves a PNG (`center_attractor_<time>.png`), any other key starts a new run once one finishes, `q` / Esc quits. Settings are constants at the top of the file.

### Center Walker Fill

`center_walker_fill.py`: starts with one lit pixel in the centre of a circle and keeps a random walker moving and painting as it finds unlit pixels, until the circle is full. A simpler relative of DLA Circle.

```bash
python3 center_walker_fill.py
python3 center_walker_fill.py --dirs 4 --steps-per-frame 50000 --fps 0
```

Options include `--width` / `--height`, `--dirs 4|8`, `--color` / `--no-color`, `--palette-mode fixed|random`, `--steps-per-frame`, `--fps` (0 = uncapped), `--render-every` and `--max-walk-steps`; `--help` lists them all. When the circle is full, any key starts again; `q` / Esc quits.

### Older snapshots

An earlier version kept for reference; use the scripts above instead.

- `maze_curses_save.py`: a saved copy of the curses maze, with the same options as `maze.py`.

## DLA Circle

Diffusion-limited aggregation growing a circular cluster, in two implementations: Python (pygame, optional Numba) and Rust (macroquad). Saved renders are the `dla_circle_*.png` files.

| Python (pygame), 13,511 particles | Rust (macroquad), 30,311 particles |
|:---:|:---:|
| <img src="dla_circle_20260222-142252.png" alt="Python DLA render: rainbow-colored branching cluster in a red circle" width="400"> | <img src="dla_circle_rust/dla_circle_20260222-220900.png" alt="Rust DLA render: larger cluster colored magenta at the center through orange to green at the tips" width="400"> |

### Python version

Run from `~/xxx`:

```bash
python dla_circle.py
```

Useful options:

```bash
# Faster Python rendering path at larger sizes
python dla_circle.py --render-mode blit --numba

# Recommended current high-performance rendered run
python dla_circle.py --render-mode blit --numba --auto-tune-numba-chunk --bench

# Preferred settings: uncap FPS, render less often, multi-walker, auto-tuned chunk, color
python dla_circle.py --render-mode blit --fps 0 --render-every 10 --steps-per-frame 200000 \
  --dynamic-spawn --numba --auto-tune-numba-chunk --color

# Adjust number of simultaneous walkers (default 8; only applies with --numba)
python dla_circle.py --render-mode blit --numba --n-walkers 16 --dynamic-spawn
python dla_circle.py --render-mode blit --numba --n-walkers 1  # single-walker (original behavior)

# Dynamic spawn + color by spawn shell (default color source)
python dla_circle.py --color --dynamic-spawn --color-source spawn

# Use final stuck shell for color instead
python dla_circle.py --color --color-source stuck

# Randomized palette each run (default) vs fixed palette
python dla_circle.py --color --palette-mode random
python dla_circle.py --color --palette-mode fixed

# Other useful knobs
python dla_circle.py --steps-per-frame 50000
python dla_circle.py --fps 0
python dla_circle.py --render-every 5
python dla_circle.py --numba-chunk 50000
python dla_circle.py --auto-tune-numba-chunk --auto-tune-seconds 3
python dla_circle.py --bench
python dla_circle.py --bench --bench-interval 5
python dla_circle.py --no-render
python dla_circle.py --exit-on-complete
python dla_circle.py --batch              # auto-save each image and restart continuously
python dla_circle.py --dirs 4             # 4-directional movement (default 8)
python dla_circle.py --spawn-mode anywhere  # walkers start anywhere (default: boundary)
python dla_circle.py --start-hit-streak 500  # stop if 500 consecutive starts land on lit pixels
python dla_circle.py --stop-on-boundary   # stop when cluster reaches circle edge (default: on)
python dla_circle.py --no-stop-on-boundary  # keep running past boundary

# Recommended no-render throughput check (avoids frame cap/chunk clipping)
python dla_circle.py --numba --no-render --bench --fps 0 --steps-per-frame 200000 --auto-tune-numba-chunk
# Lower logging overhead during bench:
python dla_circle.py --numba --no-render --bench --bench-interval 5 --fps 0 --steps-per-frame 200000 --auto-tune-numba-chunk

# Same no-render benchmark via helper script
./bench_no_render.sh
```

### Preset launchers

Two shell scripts run `dla_circle.py` with saved settings; extra arguments are passed through.

- `./dla_fast.sh`: maximum speed, 64 walkers (`--numba --n-walkers 64 --dynamic-spawn --dynamic-spawn-margin 4 --steps-per-frame 200000 --fps 0 --auto-tune-numba-chunk --color --palette-mode random --render-mode blit`).
- `./dla_neon_bloom.sh`: the colourful look, coloured by spawn shell (`--render-mode blit --numba --fps 0 --render-every 10 --steps-per-frame 200000 --color --palette-mode random --color-source spawn --dynamic-spawn`).

### Rust version

Run from `~/xxx/dla_circle_rust`:

```bash
./rust-run.sh
```

Useful options:

```bash
# Dynamic spawn + color
./rust-run.sh --color --dynamic-spawn

# Preferred high-performance settings
./rust-run.sh --color --dynamic-spawn --steps-per-frame 200000 --render-every 10 --n-walkers 8

# Throughput tuning
./rust-run.sh --steps-per-frame 200000
./rust-run.sh --render-every 5

# Number of simultaneous walkers (default 8)
./rust-run.sh --n-walkers 16 --dynamic-spawn
./rust-run.sh --n-walkers 1  # single-walker (original behavior)

# Color source: spawn shell or stuck shell
./rust-run.sh --color --color-source spawn
./rust-run.sh --color --color-source stuck

# Palette mode: randomized per run or fixed
./rust-run.sh --color --palette-mode random
./rust-run.sh --color --palette-mode fixed

# Benchmark telemetry and sim-only mode
./rust-run.sh --bench
./rust-run.sh --no-render --bench
./rust-run.sh --no-render --bench --bench-interval 5 --steps-per-frame 200000 --n-walkers 8
./rust-run.sh --steps-per-frame 250000 --render-every 5 --bench --color
./rust-run.sh --exit-on-complete
./rust-run.sh --batch              # auto-save each image and restart continuously
./rust-run.sh --dirs 4             # 4-directional movement (default 8)
./rust-run.sh --spawn-mode anywhere  # walkers start anywhere (default: boundary)
./rust-run.sh --start-hit-streak 500  # stop if 500 consecutive starts land on lit pixels
./rust-run.sh --stop-on-boundary   # stop when cluster reaches circle edge (default: on)

# Same no-render benchmark via helper script
./dla_circle_rust/bench_no_render_rust.sh
```

### Benchmark commands

Use these for consistent apples-to-apples throughput checks at `800x600`.

```bash
# Python rendered benchmark
python dla_circle.py \
  --render-mode blit \
  --fps 0 \
  --render-every 5 \
  --steps-per-frame 250000 \
  --dynamic-spawn \
  --dynamic-spawn-margin 8 \
  --max-walk-steps 200000 \
  --numba \
  --n-walkers 8 \
  --auto-tune-numba-chunk \
  --bench \
  --bench-interval 5 \
  --color

# Rust rendered benchmark (matching behavior knobs)
cd ~/xxx/dla_circle_rust
./rust-run.sh \
  --steps-per-frame 250000 \
  --dynamic-spawn \
  --dynamic-spawn-margin 8 \
  --max-walk-steps 200000 \
  --n-walkers 8 \
  --bench \
  --color

# Pure simulation benchmark (no rendering) - Python
python dla_circle.py \
  --fps 0 \
  --steps-per-frame 200000 \
  --numba \
  --n-walkers 8 \
  --auto-tune-numba-chunk \
  --no-render \
  --bench \
  --bench-interval 5

# Pure simulation benchmark (no rendering) - Python (helper script)
./bench_no_render.sh

# Pure simulation benchmark (no rendering) - Rust
./rust-run.sh \
  --no-render \
  --bench \
  --bench-interval 5 \
  --steps-per-frame 200000 \
  --n-walkers 8

# Pure simulation benchmark (no rendering) - Rust (helper script)
./dla_circle_rust/bench_no_render_rust.sh

# Note: Rust headless helper requires `xvfb-run` (package `xvfb`).
```

### Performance baseline

Recent measured results on this machine (800x600, current defaults in this repo, 2026-03-20):

| Mode | Command | Avg steps/s |
|---|---|---:|
| Python no-render | `./bench_no_render.sh` | 58,368,000 |
| Rust no-render | `./dla_circle_rust/bench_no_render_rust.sh` | 65,438,000 |
| Python rendered | `python dla_circle.py --render-mode blit --fps 0 --render-every 10 --steps-per-frame 200000 --dynamic-spawn --numba --auto-tune-numba-chunk --color --bench` | 52,707,000 |
| Rust rendered | `./rust-run.sh --steps-per-frame 250000 --dynamic-spawn --dynamic-spawn-margin 8 --max-walk-steps 200000 --n-walkers 8 --bench --color --render-every 10` | 51,287,000 |

Notes:
- No-render: Rust leads Python+Numba by ~12%. Bottleneck in both is the simulation loop.
- Rendered: Rust and Python+Numba are within ~3% of each other (both using `--render-every 10`). The bottleneck was the GL buffer swap (`next_frame`) being called on every simulation batch (~157×/s) rather than only when the display actually updates (~15×/s with render-every 10). The fix throttles `next_frame` to match `render_every`. Rust also uses a GPU-side render target for incremental pixel draws, avoiding the full 1.92 MB CPU→GPU texture upload per rendered frame.
- These are empirical runs, not theoretical maxima.
- `--bench` logging itself has small overhead; use `--bench-interval 5` (or higher) for lower logging cost.
- Results will vary with CPU, compiler flags, window system, and background load.

### Optimization history

- Rust rendered-mode optimizations (now within ~3% of Python+Numba rendered):
  - `next_frame().await` (GL buffer swap) throttled to match `render_every` in render mode — was firing on every simulation batch (~157×/s) regardless of whether the display had changed; now fires only when a new frame is shown (~15×/s with `--render-every 10`). This was the dominant rendering bottleneck.
  - Replaced CPU-side `Image`/`Texture2D` with a GPU-side `RenderTarget`; newly-stuck pixels are drawn as tiny rectangles directly onto the render target (a few KB of vertex data per rendered frame) instead of uploading the full 1.92 MB texture.
- Rust hot-path optimizations (~2x throughput improvement, now 12% ahead of Python+Numba):
  - Replaced `rand::rng()` with inline XorShift64 (same algorithm as the Numba path); eliminates ChaCha8 overhead from the per-step RNG call.
  - Step direction selection now uses XorShift + bitmask (`& (step_n-1)`) with random retry, matching the Numba approach; removed the two-phase sequential scan.
  - `has_lit_neighbor` is now `#[inline(always)]`.
  - `step_count`/`step_mask` and all hot-path `args.*` flags hoisted out of the inner loop as locals.
  - `next_frame().await` (macroquad SDL event pump) throttled to 10 Hz in `--no-render` mode; previously ran at simulation frame rate (~220 Hz) and consumed ~25% of wall time doing nothing useful.
  - `codegen-units = 1` and `panic = "abort"` added to `[profile.release]`.
- Added `--n-walkers N` (default 8): runs N simultaneous walkers in `--numba` mode. Each slot spawns independently near the growth front and sticks independently, so the cluster fills ~N× faster per outer step. Use `--n-walkers 1` to restore single-walker behavior.
- Movement direction selection now uses a bitmask (`& (step_n-1)`) instead of modulo since `step_n` is always 4 or 8 (powers of 2). Eliminates the most expensive operation in the per-step hot path.
- `has_lit_neighbor_i_numba`, `rng_next_u64`, and `rng_rand_below` now compile with `inline='always'`, removing Numba function-call overhead in the inner loop.
- Removed the per-call zero-state guard from `rng_next_u64` (seeds are initialized with `| 1`, making it dead code).
- Walker state (`walker_is`, `prev_is`, `walker_steps_arr`, `spawn_shells`) is now kept in in-place numpy arrays; the Numba function no longer returns walker scalars, reducing Python/Numba boundary overhead.
- Python hot loop moved into a chunked `@njit` simulation path for `--numba`.
- Dynamic spawn now uses nearest-nonempty-shell lookup tables (no per-spawn shell scan loop).
- Added Python chunk controls: `--numba-chunk`, `--auto-tune-numba-chunk`, `--auto-tune-seconds`.
- Added benchmark telemetry in both Python and Rust with `--bench` (and Python `--bench-interval`).
- Added pure simulation mode in both Python and Rust with `--no-render`.
- In Python `--numba` mode, color packing is done in Numba and blit updates are vectorized.

## System update script

`update.sh` updates everything installed on the machine in one pass, running only the steps whose tool is present:

- **Package managers:** Homebrew (update, upgrade, cleanup), APT (update, full-upgrade, autoremove, clean), DNF, pacman
- **Global npm packages:** shows `npm outdated -g`, runs `npm update -g`, then lists exactly which top-level packages were added or changed (npm's own "changed N packages" counts dependencies too). `npm outdated` exits 1 whenever anything is outdated, so that exit code is ignored, but its stderr is left visible so registry or network errors still show.
- **Toolchains:** `rustup update`; Go in `~/.local/go`, upgraded to the latest release from go.dev with its SHA-256 checked before the old install is replaced; TeX Live (`tlmgr update --self --all`)
- **Apps:** `claude update`, Flatpak, Snap
- **Upstream source releases:** if `~/bin/check-source-releases.sh` exists (a symlink to [`datadisk/check-source-releases.sh`](#data-disk-tools-datadisk)), runs it; any `NEW:` or `MISSING:` line it prints is repeated at the top of the summary. Off machines without `/data/source` it just says it skipped.

Each step that fails is reported and the rest still run; the summary lists the failed steps and the script exits 1 if there were any.

```bash
./update.sh
```

`~/bin/update.sh` is a symlink to this file, so edits here are live.

## Data disk tools (`datadisk/`)

Scripts for the local `/data` disk (a 6 TB VHDX under WSL) that holds software mirrors and a reference source tree. They're specific to that machine.

### `mirror.sh`

Keeps rsync mirrors of software archives in `/data/mirrors/<name>`, one upstream module per folder. `mirror.sh <name>...` runs each named mirror in turn, `mirror.sh --all` runs all of them (alphabetically; about 696 GiB upstream in total as of 2026-12-21), `mirror.sh --resume` runs whatever earlier runs started but didn't finish, and `mirror.sh` on its own (or `--list`) shows them all with their sources. `mirror.sh --help` (or `-h`) explains the options.

| Name | Source |
|---|---|
| `gnu`, `alpha` | ftp.gnu.org and alpha.gnu.org, via ftp.funet.fi |
| `cpan`, `rtfm` | CPAN and rtfm.mit.edu (Usenet FAQs), via ftp.funet.fi |
| `ctan` | CTAN, via mirrors.rit.edu |
| `if-archive` | the Interactive Fiction Archive's own rsync service, rsync.ifarchive.org (funet's copy stopped updating in November 2023) |
| `cran` | CRAN's master server, source only (`bin/`, the prebuilt Windows/macOS packages, is excluded: 461 of 654 GiB) |
| `netlib` | netlib.org |
| `rfc` | ftp.rfc-editor.org (all RFCs) |
| `internet-drafts` | rsync.ietf.org, active drafts only (rfc-editor.org no longer has this module) |

Every mirror runs `rsync -avP --delete` (`-avzP` for the rfc-editor, IETF and CRAN servers). `netlib` adds `--chmod=D755`, because its server lists its top directory as mode 0644 and a copy with that mode can't be entered. `--delete` is safe here because no mirror's folder holds another's. Before each mirror (not just once, since `--all` runs for hours) the script `cd`s into the mirror root, which mounts `/data` (a systemd automount of a VHDX attached at Windows logon), and requires the device mounted exactly at `/data` to be the data disk's UUID link (`findmnt -M /data -t ext4 -o SOURCE` `-ef` `/dev/disk/by-uuid/...`; `findmnt`/`lsblk` show no UUID for a regular user under WSL). If not, it stops the whole batch there with exit 1. That catches a missing or swapped disk when the check runs; a swap in the moment between the last check and rsync opening the folder would go unnoticed. A failed rsync stops the batch there (exit 1), so the error is the last thing on screen; it also lists the mirrors after it that didn't run, and `mirror.sh --resume` runs everything still pending, in alphabetical order, including any left over from earlier runs. For that, each run adds its mirrors to a pending list (`~/.local/state/mirror.sh/pending`) before it starts and takes each one off when it succeeds, so Ctrl-C or a reboot can be resumed too; `--resume` refuses to start while another run is active. Runs of different mirrors can overlap, but a run that reaches a mirror another run is updating waits for it (the lock is on the mirror's folder, so it works between runs with different state files). Once it has the lock, the script checks the disk again and that the folder is still the one it locked, and stops with exit 1 if not. If the pending list can't be read, or a mirror can't be added to it, the script stops with exit 1 before that transfer. If a mirror succeeds but can't be taken off the list, it stays pending, the batch carries on, and the final exit status is 1. An unknown name exits 2 without running anything. The script body runs from a function that bash reads completely before starting, so editing the file during a long mirror can't change what's running. `~/bin/mirror.sh` is a symlink to it. Tests: `python3 -m unittest test_mirror` (fake `rsync` and `findmnt`, offline).

### `check-source-releases.sh`

`/data/source` keeps one folder per package (glibc, gcc, gdb, binutils, bash, Emacs, the WSL kernel, V7 and 4.3BSD from TUHS, ...). The policy is to keep the latest upstream release plus every version installed or running on the machine, each as tarball + signature + unpacked tree. This script checks both halves and prints one line per finding:

- `NEW: <pkg> <latest> (have <kept>)`: a newer upstream release exists. Upstream comes from a per-package rule: the ftp.gnu.org listing, another listing (byacc on invisible-island.net), the latest GitHub release (flex, WSL kernel; GitHub's "latest" excludes prereleases), or an rsync dry run against the TUHS server (V7, 4.3BSD). Version patterns only accept plain numeric releases, so `-rc`/`-beta` tarballs never count, and versions are compared with `sort -V` after the archive suffix is stripped (so 3.8 doesn't sort above 3.8.2). bash's official patches (`bash53-NNN`) are checked too.
- `MISSING: <pkg> <version> (<where>) has no tarball in /data/source/<pkg>`: an installed or running version (`ldd`, every `gcc` including `/opt` and Linuxbrew builds, the system and Linuxbrew `ld`, `gdb`, `make`, `gawk`, `bison`, `infocmp -V`, `emacs`, bash and its patch level, `uname -r` for the WSL kernel) isn't kept. Distro suffixes are dropped and trailing `.0`s don't count (`2.46` is `binutils-2.46.0`). A version ending in a build date (`2.47.20260726`, `6.6.20251230`) counts as kept only if the kept release tarball itself reports that same date (`BFD_VERSION_DATE` in binutils' `bfd/version.h`, `NCURSES_PATCH` in ncurses' `dist.mk`, read straight out of the archive, so an unpacked tree from some other archive can't vouch for it): binutils and ncurses releases print their own date, so those builds are the exact release source, while a snapshot dated later is reported as `MISSING:` ("is a dated build; the kept binutils 2.47 reports date 20260726, not 20261115").
- `NOTE: <pkg>: ...`: a folder with no rule, so a new folder never goes unchecked silently.
- `<pkg> <version> is current`, and a final `installed versions kept: ...` line.

It exits 1 if any upstream listing can't be fetched or parsed (with `ERROR:` lines on stderr), and exits 0 with `skipped:` where `/data/source` doesn't exist. `SOURCE_ROOT`, `TUHS_MIRROR`, `GCC_BINS` and `LD_BINS` can be overridden. `update.sh` runs it through the `~/bin` symlink. `test_check_source_releases.py` tests it offline, with a fake source tree and fake `curl`, `rsync` and toolchain commands, plus `update.sh`'s hook for it.

```bash
datadisk/check-source-releases.sh
python3 -m unittest test_check_source_releases
```

## Laptop tools (`laptop/`)

For the Debian 13 laptop (GNOME).

### `zoom-update-check.sh`

Zoom publishes no apt repository for Linux, only `.deb` downloads, so `apt upgrade` never updates it. This script compares the installed `zoom` package with the version Zoom's latest-download link (`https://zoom.us/client/latest/zoom_amd64.deb`) redirects to (`https://cdn.zoom.us/prod/<version>/zoom_amd64.deb`), using HEAD requests only, and prints one line: `NEW: zoom <latest> (installed <installed>): <deb url>` or `OK: no newer Zoom release (installed <installed>)`. Requests are HTTPS-only (redirects too), and the final URL must be exactly `https://cdn.zoom.us/prod/<version>/zoom_amd64.deb` or the check fails. The installed version comes from dpkg's package state (`${db:Status-Status}`), so a held `zoom` is still checked. Versions are compared with `dpkg --compare-versions`. With `--notify` it also pops up a desktop notification when there's an update, via `gdbus` and the freedesktop notification service (the laptop has no `notify-send`); a notification that can't be shown is reported on stderr without failing. Exit 0 for NEW or OK, 1 if Zoom isn't installed or the latest version can't be worked out, 2 for usage errors.

`zoom-update-check.service` and `zoom-update-check.timer` run it daily as a systemd user timer (`Persistent=true`, so a missed day runs at the next login). Install on the laptop:

```
install -D -m 755 zoom-update-check.sh ~/.local/bin/zoom-update-check.sh
install -D -m 644 -t ~/.config/systemd/user zoom-update-check.service zoom-update-check.timer
systemctl --user daemon-reload
systemctl --user enable --now zoom-update-check.timer
```

To update after a NEW: download the `.deb` from the URL shown, check its signature as in [Zoom's Linux package verification guide](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0063726), and `sudo apt install ./zoom_amd64.deb`. Slack doesn't need this: it has an apt repository at packagecloud.io, which its `.deb` sets up through `/etc/cron.daily/slack` (it writes `/etc/apt/sources.list.d/slack.list` once, controlled by `repo_add_once` in `/etc/default/slack`, and rewrites the signing key to `/etc/apt/trusted.gpg.d/slack-desktop.gpg` every day). On Debian 13 that key copy fails: it's self-certified with SHA-1, and when tested on its own on 2026-12-21, apt's `sqv` rejected it ("Signing key on DB085A08CA13B8ACB917E0F6D938EC0D038651BD is not bound ... SHA1 is not considered secure"). packagecloud's current copy of the same key, from `https://packagecloud.io/slacktechnologies/slack/gpgkey`, is certified with SHA-512 and verifies the repository.

Recommended setup: scope that key to Slack's repository, so no other source can use it. First check that `/etc/default/slack` contains `repo_add_once="false"` (Slack's cron script sets it after adding the repository the first time); if it says `"true"`, the script would recreate `slack.list` the next day. Then check that the downloaded key's fingerprint is `DB08 5A08 CA13 B8AC B917  E0F6 D938 EC0D 0386 51BD` (`gpg --show-keys`), and:

```
sudo install -D -m 644 slack-packagecloud.asc /etc/apt/keyrings/slack-packagecloud.asc
sudo rm /etc/apt/sources.list.d/slack.list
sudo tee /etc/apt/sources.list.d/slack.sources <<'END'
Types: deb
URIs: https://packagecloud.io/slacktechnologies/slack/debian/
Suites: jessie
Components: main
Signed-By: /etc/apt/keyrings/slack-packagecloud.asc
END
sudo apt update
```

If you'd used the `trusted.gpg.d` workaround below, then once that `apt update` succeeds, remove the global copy (`sudo rm /etc/apt/trusted.gpg.d/slack-packagecloud.asc`) and run `sudo apt update` again to confirm the scoped source still verifies on its own.

It has to be a separate `slack.sources` file, not a `[signed-by=...]` option in `slack.list`: the cron script rewrites `slack.list` back to its plain `deb` line whenever the active line differs. With `slack.list` gone and `repo_add_once="false"`, the script leaves the repository alone. If a future Slack package ever recreates `slack.list`, delete it again (apt will complain that the repository is configured twice).

The laptop uses this setup (since 2026-12-21). A quicker workaround, putting the SHA-512 copy in `/etc/apt/trusted.gpg.d/` next to the cron's copy and leaving `slack.list` alone, also works, but anything in `trusted.gpg.d` is trusted for every repository that has no `Signed-By`, not just Slack's. (The cron still writes its own `slack-desktop.gpg` there daily; it was rejected by `sqv` when tested alone, but a later Slack package could replace it with a copy that isn't.) Tests: `python3 -m unittest test_zoom_update_check` (fake `curl`, `dpkg-query` and `gdbus`; needs the real `dpkg`).

## My own early programs (`my-stuff/`)

Programs I wrote myself years ago in Python 2, mostly with pygame, now ported to Python 3. The originals were committed unchanged first, and each port is its own commit, so `git log -p my-stuff/` shows exactly what changed. The ports keep the original code and style; `pyproject.toml` lists the ruff style rules they're exempt from. `test_my_stuff.py` runs each one: the pygame programs headless, either until the picture is finished or for a few seconds.

| File | What it is | Ported |
|---|---|---|
| `maze2.py` | Graphical maze: randomized depth-first search drawing straight colored runs (draws the corridors, not the walls) | yes |
| `maze3.py` | The same generator drawn as a classic maze with thin white walls: starts from a full grid and knocks walls out as it carves, and with `--color` fills each straight run with its own random color like `maze2.py`. Carves 60 runs a second (`runs_per_second`), about 15 seconds a maze; entrance top-left, exit bottom-right. By default it fills a 1024×768 window (63×47 cells); `--width` and `--height` fix the size in cells and size the window to fit, and `--cell` sets the cell size in pixels (default 16) | new in Python 3 |
| `circle3.py` | Diffusion-limited aggregation: one walker at a time, launched from a circle that grows in four steps (25% to 100% of the radius). Plain Python, no speedups: a full run takes over 10 minutes. `dla_circle.py` is the fast version | yes |
| `fractal.py` | An early DLA: walkers start on a circle and stick to the cluster growing from the center | yes |
| `simple_fractal.py` | An earlier, simpler DLA: walkers start at a random window edge | yes |
| `lisajous.py` | A point accelerating toward the center, drawing until it keeps retracing its own path; the original of `center_attractor.py` | yes |
| `worm2.py` | A worm up to 10,000 pixels long that crawls between random points, erasing its tail as it goes | yes |
| `fringe.py` | Fans of lines from every 5th pixel of the window edge to one random point | yes |
| `random_square.py` | Fills a 900×900 window with random black and white pixels, one at a time | yes |
| `bounce6.py` | Single-player bounce (Pong-style) game: the mouse moves the paddle, and the ball speeds up every 1,000 frames | yes |
| `convert5.py` | Converts every gzip/bzip2/lzma/xz archive under the given paths to the chosen format, testing each before and after; keeps the originals (deleting was never switched on) | yes |
| `shuffle2.py` | Fisher–Yates shuffle of a 52-card deck | yes |
| `bubb2.py` | Bubble and selection sorts; times a selection sort of 5,000 numbers | yes |

## License

MIT. See [LICENSE](LICENSE).
