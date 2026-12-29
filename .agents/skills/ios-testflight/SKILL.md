---
name: ios-testflight
description: Build, verify, archive, and upload OtterFactory iOS apps to TestFlight headlessly using the local App Store Connect API key.
---

# iOS builds and TestFlight

Read the checkout's `AGENTS.md` and `README.md` before building. Keep DerivedData,
result bundles, archives, export plists, and logs under the active workdirectory's
`artifacts/` folder outside all repo checkouts. Never stage or commit build outputs.

## Verify and bump

- Ensure required sibling packages exist in the workdirectory (such as `OtterDesign`),
  and run `xcodegen generate` first in projects generated from `project.yml`.
- If persistence models changed, record and run the repo's backward-compatibility
  store tests before archiving (for example, `OtterFitTests/SavedDataTests`).
- Run unit and simulator tests with `-derivedDataPath` and `-resultBundlePath`
  inside the task's `artifacts/` folder.
- For each new TestFlight upload, raise `CURRENT_PROJECT_VERSION` by `1` across
  target build configurations and land the version bump with the task's code.

## Archive unsigned

Build a Release archive for generic iOS with signing deferred to export:

```sh
xcodebuild archive \
  -project <App>.xcodeproj -scheme <Scheme> -configuration Release \
  -destination 'generic/platform=iOS' \
  -derivedDataPath "$TASK/artifacts/DerivedData" \
  -archivePath "$TASK/artifacts/archives/<App>-<Build>.xcarchive" \
  CODE_SIGNING_ALLOWED=NO
```

## Sign and upload headlessly

The helper reads the signing team from the archive. For unsigned archives it
matches the bundle ID against the scheme’s Release settings in the task’s
`<Scheme>/<Scheme>.xcodeproj` or the current directory’s `<Scheme>.xcodeproj`.
For other layouts, pass `--team-id TEAM_ID`. That flag takes precedence over
an optional `ASC_TEAM_ID` in the local API key file, then automatic detection.
Confirm that the team matches the app and API key before signing.
Run [export_upload.py](export_upload.py) in this skill folder (`--dry-run` signs and
exports a local `.ipa` without uploading):

```sh
python3 <factory>/.agents/skills/ios-testflight/export_upload.py \
  "$TASK/artifacts/archives/<App>-<Build>.xcarchive"
```

- **Why manual profile export:** Xcode GUI Apple ID logins expire and require 2FA, and
  Apple blocks Team API Keys from Cloud Managed Distribution signing (`Cloud signing
  permission error`). `export_upload.py` unlocks `~/.appstoreconnect/signing.keychain-db`
  (local `Apple Distribution` identity), ensures an `ACTIVE` `IOS_APP_STORE` profile
  bound to that certificate exists via App Store Connect `POST /v1/profiles`, and runs
  `xcodebuild -exportArchive` (`signingStyle: manual`) with `PATH=/usr/bin:/bin:/usr/sbin:/sbin`
  so Homebrew's `rsync` cannot break export (`"Copy failed"`).
- **New machine bootstrap:** If `~/.appstoreconnect/api-key.env` is missing, request
  `issuer_id`, `key_id`, and **pasted** `.p8` text via T3 `request_secret` (`delivery:
  "file"`, never plain chat or `~/Downloads/` paths blocked by macOS TCC), mint a
  `DISTRIBUTION` certificate via `POST /v1/certificates`, import it into
  `~/.appstoreconnect/signing.keychain-db` (`0700` dirs, `0600` files) with
  `security set-key-partition-list -S apple-tool:,apple:,codesign:`, and never print
  or commit keys or passwords.
- **Verification:** Confirm `** EXPORT SUCCEEDED **` (`Uploaded <App>`). Upload
  acceptance means App Store Connect began processing, not immediate tester availability.
