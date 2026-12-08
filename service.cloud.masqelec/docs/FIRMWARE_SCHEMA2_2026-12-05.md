# Cloud masQelec 2.3.20: firmware schema 2

Date: 2026-12-05
Development: G3BD-P334D36
Director generation: 21

## Objective

Allow devices running older compatible firmware to update
directly to the latest signed firmware without requiring
intermediate firmware installations.

The maintenance addon is responsible for coordinating
the update process.

Explicit source-version allowlists prevented older devices
from receiving otherwise compatible firmware updates.

## Supported manifest schemas

### Schema 1

Legacy signed manifests remain supported.

The source_versions field remains mandatory for schema 1.

Source-version restrictions apply when an update is needed,
not when the installed firmware is already current or newer.

### Schema 2

The source_versions field is removed.

There is no minimum source firmware version within the
supported director generation.

A schema 2 manifest containing source_versions is rejected.

Manifest fields remain strictly validated.

The GitHub publication envelope remains schema 1.
The envelope schema and signed manifest schema are separate.

Existing bootstrap trust resources remain unchanged.

## Firmware selection

The director generation is explicitly configured by policy.

Current production generation: 21.

Supported targets:

- Amlogic-ng.arm
- Amlogic-ne.aarch64

The firmware target must match the device architecture.

The current implementation rejects source firmware from
a different major generation.

Future migration between generations requires separate
design and validation before activation.

## Version decisions

For a compatible, enabled and authenticated publication:

- Older firmware version: update available.
- Same version with older known build: update available.
- Same version and same known build: UP_TO_DATE.
- Same version with newer known build: no downgrade.
- Newer firmware version: LOCAL_NEWER.
- Unknown local build where comparison is required:
  LOCAL_BUILD_UNKNOWN.

Versions are compared numerically.

Build timestamps are compared chronologically.
Git commit hashes are not chronological version numbers.

## Security invariants

- Ed25519 manifest authentication.
- SHA256 package verification.
- Strict target validation.
- Explicit director generation.
- Minimum maintenance addon version.
- Monotonic publication sequence.
- Anti-rollback state.
- Failed-package tracking.
- Isolated package preparation.
- Persistent installation transaction.
- Explicit user consent.
- Safe default consent dialog selection.
- Controlled native update staging.
- Post-reboot health verification.
- Conservative candidate cleanup.

The native firmware installer remains responsible for
writing the system update.

A guaranteed rollback during interrupted native writes
is not provided.

## Production distribution

Firmware distribution:

- Repository: masQelec/cloud.masqelec
- Branch: 21
- Signed publication metadata: firmware/21/<target>/
- Firmware packages: GitHub Releases

Cloud maintenance addon distribution remains separate
through the Kodi addon repository.

The maintenance addon must be updated before activating
schema 2 production metadata.

Native Settings firmware updates are disabled in the
validated firmware packages.

## Validation

Automated tests:

- Cloud regression: 2661 PASS
- Firmware publication tools: 149 PASS
- Cloud packaging: 8 PASS
- rclone configuration tools: 22 PASS
- Tvheadend update tools: 17 PASS

Total: 2857 PASS.

Schema 2 simulated complete update cycles:

- NG from 21.0
- NG from 21.2.3
- NE from 21.1
- NE from 21.2.4

Negative scenarios include:

- Invalid signatures.
- Corrupt firmware content.
- Cross-target packages.
- Cross-generation source firmware.
- Insufficient addon version.
- Disabled publications.
- Sequence rollback.
- Downgrade attempts.

## Physical validation

MASTER:

- Architecture: Amlogic-ng.arm
- Firmware: 21.3.1
- Firmware build: 20261204191001
- Build commit: 084d69cef774c280674c584c94e20af3fffd7fcf
- Cloud upgraded from 2.3.19 to 2.3.20.
- Kodi PID remained unchanged.
- No system reboot.
- Two rclone FUSE mounts and four bind mounts operational.
- PVR maintenance and health checks passed.
- STRM catalogue preserved.
- Startup report uploaded successfully.
- Publication sequence advanced from 2 to 3.
- Firmware result: UP_TO_DATE.
- Active firmware transactions: zero.
- Native update directory: empty.

CLIENT:

- Previous physical migration from 21.2.5 to 21.3.1 passed.
- Cloud 2.3.20 accepted by architectural equivalence
  following the project owner's decision.
- Separate manual installation of 2.3.20 was not performed.

NE:

- Firmware package audit passed.
- Automated schema 2 integration passed.
- Physical NE firmware migration remains unverified.

Physical MASTER validation passed with both production
schema 1 and schema 2 metadata.

## Known observations

MASTER startup required 249 seconds.

VideoLibrary.Scan consumed 231 seconds and completed
normally. This was not a firmware-worker failure.

An old candidate registry entry exists without a physical
package directory. It is not an active transaction and
must not be removed without sufficient evidence.

The current startup architecture was not modified.

## Release artifact

service.cloud.masqelec-2.3.20.zip

SHA256:
460e3774a677870e2969a503c81f2598d8e89ef9667a86acdef77fb6d22d386f

The ZIP was independently rebuilt twice with identical
content and digest.

Production runtime firmware support is enabled during
packaging. The source-tree laboratory default is disabled.

The source addon.xml version is managed separately from
the generated release package version.

The project owner confirmed distribution of 2.3.20
through the Kodi addon repository.

## Final production activation

Date: 2026-12-05

Both production schema 2 publications were completed
successfully using the revised administrative publisher.

NG:
- Release: firmware-21-ng-000004
- Sequence: 4
- Release ID: 469896583
- Asset ID: 834637990

NE:
- Release: firmware-21-ne-000003
- Sequence: 3
- Release ID: 469897374
- Asset ID: 834641623

Both publications:
- Firmware version 21.3.1.
- Minimum Cloud version 2.3.20.
- Enabled.
- No source_versions field.
- Same-generation update policy.
- Signed metadata verified.
- GitHub asset digest verified.
- Administrative journals closed.
- Previous releases preserved.

Production distribution commit after both publications:
edffae0caa90edbd6e0bde4f492e1fcb8db9e67c

## Final MASTER production validation

G3BD-P334D36K7: PASS

The MASTER recognized the production NG schema 2 manifest.

- Highest sequence: 4.
- Firmware result: UP_TO_DATE.
- Failed packages: zero.
- No active transaction detected by preflight.
- Native update directory empty at preflight.
- Kodi PID unchanged: 4321.
- No Kodi or system restart during K7.
- PVR maintenance: PASS.
- Tvheadend: UP_TO_DATE.
- rclone mounts operational.
- STRM catalogue unchanged.
- Periodic workers started.
- Startup report uploaded successfully.

Authenticated manifest SHA256:
040d5d11a93e670a7b3cbf8ad77a72be0451efc94271e27d16350aacfbb5e900

The persistent release-state schema remains 1.
This is independent of the signed manifest schema 2.

No addon restart was required by K7 because sequence 4
had already been received.

The inspected startup log shows initialization at
01:54:01 and firmware UP_TO_DATE at 01:54:30.

Total initialization time: 29 seconds.
VideoLibrary.Scan duration: 13 seconds.

The reason for the preceding addon startup was not
established by K7. Autonomous six-hour periodic
refresh was not independently demonstrated.

## Remaining validation limitations

- CLIENT 2.3.20 accepted by project-owner equivalence.
- Physical NE firmware migration remains unverified.
- Cross-generation migration is outside this release.
- Native installer interruption rollback is not guaranteed.
- Delayed GitHub draft visibility recovery is tested
  automatically but was not observed during K6.

Development and production publication phase completed.
