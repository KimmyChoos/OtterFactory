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

1. Write `$TASK/artifacts/archives/ExportOptions.plist` with `method` set to
   `app-store-connect`, `destination` set to `upload` (or `export` for a local
   signing dry run), `signingStyle` set to `automatic`, and `teamID` set to the
   project's `DEVELOPMENT_TEAM`.
2. Authenticate with the local **Admin** App Store Connect Team API Key at
   `~/.appstoreconnect/api-key.env` (`ASC_KEY_PATH`, `ASC_KEY_ID`, `ASC_ISSUER_ID`),
   which supports Cloud Managed `Apple Distribution` signing without interactive 2FA.
   Do not rely on Xcode GUI Apple ID sessions, which expire. If `api-key.env` is
   missing, request `issuer_id`, `key_id`, and the **pasted** `.p8` text via T3
   `request_secret` (`delivery: "file"`, never plain chat and never a `~/Downloads/`
   path blocked by macOS TCC) and store them in `~/.appstoreconnect/` (`0700`
   directories, `0600` files). Never print or commit `.p8` contents.
3. Run `xcodebuild -exportArchive` with system `PATH` only (Homebrew's `rsync`
   breaks export with `"Copy failed"`) and Electron/XPC variables unset:

   ```sh
   . "$HOME/.appstoreconnect/api-key.env"
   env -u __CFBundleIdentifier -u XPC_SERVICE_NAME -u XPC_FLAGS -u ELECTRON_RUN_AS_NODE \
     PATH=/usr/bin:/bin:/usr/sbin:/sbin \
     xcodebuild -exportArchive \
     -archivePath "$TASK/artifacts/archives/<App>-<Build>.xcarchive" \
     -exportOptionsPlist "$TASK/artifacts/archives/ExportOptions.plist" \
     -exportPath "$TASK/artifacts/archives/export-<App>-<Build>" \
     -allowProvisioningUpdates \
     -authenticationKeyPath "$ASC_KEY_PATH" \
     -authenticationKeyID "$ASC_KEY_ID" \
     -authenticationKeyIssuerID "$ASC_ISSUER_ID"
   ```

4. Confirm `** EXPORT SUCCEEDED **` (`Uploaded <App>`). Upload acceptance means
   App Store Connect began processing, not immediate tester availability.
