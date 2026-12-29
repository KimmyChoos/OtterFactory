#!/usr/bin/env python3
"""Headless iOS TestFlight signing and upload via local App Store Connect API key."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import plistlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

API_BASE = "https://api.appstoreconnect.apple.com"
CLEAN_ENV_DROP = ("__CFBundleIdentifier", "XPC_SERVICE_NAME", "XPC_FLAGS", "ELECTRON_RUN_AS_NODE")


def load_env(path: pathlib.Path) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"Missing {path}; bootstrap ~/.appstoreconnect/api-key.env first.")
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip("'\"")
    for req in ("ASC_KEY_ID", "ASC_ISSUER_ID", "ASC_KEY_PATH", "ASC_KEYCHAIN_PATH", "ASC_KEYCHAIN_PASS"):
        if not values.get(req):
            raise SystemExit(f"Missing {req} in {path}")
    return values


def unlock_signing_keychain(kc_path: str, kc_pass: str) -> set[str]:
    subprocess.run(["/usr/bin/security", "unlock-keychain", "-p", kc_pass, kc_path], check=True)
    raw = subprocess.run(
        ["/usr/bin/security", "list-keychains", "-d", "user"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    kcs = [line.strip().strip('"') for line in raw if line.strip()]
    if kc_path not in kcs:
        kcs.append(kc_path)
        subprocess.run(["/usr/bin/security", "list-keychains", "-d", "user", "-s", *kcs], check=True)
    ident_out = subprocess.run(
        ["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"],
        capture_output=True, text=True, check=True,
    ).stdout
    hashes = {
        m.group(1).upper()
        for m in re.finditer(r'\b([0-9A-Fa-f]{40})\s+"Apple Distribution:[^"]+"', ident_out)
    }
    if not hashes:
        raise SystemExit("No valid 'Apple Distribution' identity found in keychain.")
    return hashes


def make_jwt(key_id: str, issuer_id: str, key_path: str) -> str:
    def b64u(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    now = int(time.time())
    hdr = b64u(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}, separators=(",", ":")).encode())
    pld = b64u(json.dumps({"iss": issuer_id, "iat": now, "exp": now + 600, "aud": "appstoreconnect-v1"}, separators=(",", ":")).encode())
    der = subprocess.run(
        ["/usr/bin/openssl", "dgst", "-sha256", "-sign", key_path],
        input=f"{hdr}.{pld}".encode(), capture_output=True, check=True,
    ).stdout
    idx = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    r_len = der[idx + 1]
    r = der[idx + 2 : idx + 2 + r_len].lstrip(b"\x00").rjust(32, b"\x00")
    idx = idx + 2 + r_len
    s_len = der[idx + 1]
    s = der[idx + 2 : idx + 2 + s_len].lstrip(b"\x00").rjust(32, b"\x00")
    return f"{hdr}.{pld}.{b64u(r + s)}"


def api_call(token: str, method: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{API_BASE}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise SystemExit(f"App Store Connect {method} {path} failed ({e.code}): {e.read().decode()[:500]}")


def ensure_appstore_profile(token: str, bundle_id: str, local_sha1s: set[str]) -> str:
    certs = api_call(token, "GET", "/v1/certificates?limit=200").get("data", [])
    cert_id = None
    for c in certs:
        attrs = c.get("attributes", {})
        if attrs.get("certificateType") in ("DISTRIBUTION", "IOS_DISTRIBUTION") and attrs.get("certificateContent"):
            sha1 = hashlib.sha1(base64.b64decode(attrs["certificateContent"])).hexdigest().upper()
            if sha1 in local_sha1s:
                cert_id = c["id"]
                break
    if not cert_id:
        raise SystemExit("No DISTRIBUTION certificate in App Store Connect matches local keychain identity.")

    bundles = api_call(token, "GET", "/v1/bundleIds?limit=200").get("data", [])
    bundle_rec_id = next((b["id"] for b in bundles if b.get("attributes", {}).get("identifier") == bundle_id), None)
    if not bundle_rec_id:
        safe_name = re.sub(r"[^A-Za-z0-9 ]+", " ", bundle_id).strip()
        created = api_call(token, "POST", "/v1/bundleIds", {
            "data": {
                "type": "bundleIds",
                "attributes": {"identifier": bundle_id, "name": f"OtterFactory {safe_name}", "platform": "IOS"},
            }
        })
        bundle_rec_id = created["data"]["id"]

    profile_name = f"OtterFactory AppStore {bundle_id}"
    profiles = api_call(token, "GET", "/v1/profiles?limit=200&include=certificates").get("data", [])
    chosen = None
    for p in profiles:
        attrs = p.get("attributes", {})
        if attrs.get("name") == profile_name and attrs.get("profileType") == "IOS_APP_STORE":
            rel_certs = [
                rc["id"]
                for rc in p.get("relationships", {}).get("certificates", {}).get("data", [])
            ]
            if attrs.get("profileState") == "ACTIVE" and (not rel_certs or cert_id in rel_certs):
                chosen = p
                break
            api_call(token, "DELETE", f"/v1/profiles/{p['id']}")

    if not chosen:
        chosen = api_call(token, "POST", "/v1/profiles", {
            "data": {
                "type": "profiles",
                "attributes": {"name": profile_name, "profileType": "IOS_APP_STORE"},
                "relationships": {
                    "bundleId": {"data": {"type": "bundleIds", "id": bundle_rec_id}},
                    "certificates": {"data": [{"type": "certificates", "id": cert_id}]},
                },
            }
        })["data"]

    uuid = chosen["attributes"]["uuid"]
    content = base64.b64decode(chosen["attributes"]["profileContent"])
    for folder in (
        pathlib.Path.home() / "Library/Developer/Xcode/UserData/Provisioning Profiles",
        pathlib.Path.home() / "Library/MobileDevice/Provisioning Profiles",
    ):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{uuid}.mobileprovision").write_bytes(content)
    return profile_name


def read_archive_bundle_id(archive_path: pathlib.Path) -> str:
    info_plist = archive_path / "Info.plist"
    if not info_plist.is_file():
        raise SystemExit(f"Missing Info.plist in archive {archive_path}")
    info = plistlib.loads(info_plist.read_bytes())
    bundle_id = info.get("ApplicationProperties", {}).get("CFBundleIdentifier")
    if not bundle_id:
        raise SystemExit(f"Missing ApplicationProperties.CFBundleIdentifier in {info_plist}")
    return bundle_id


def detect_team(archive: pathlib.Path, bundle_id: str) -> str | None:
    info = plistlib.loads((archive / "Info.plist").read_bytes())
    team = info["ApplicationProperties"].get("Team")
    if team:
        return team

    # Unsigned archives usually have an empty Team. Prefer the original checkout.
    scheme = info.get("SchemeName")
    if not scheme or pathlib.Path(scheme).name != scheme or scheme in (".", ".."):
        return None
    project = pathlib.Path.cwd() / f"{scheme}.xcodeproj"
    for parent in archive.parents:
        if (parent / "workdirectory.json").is_file():
            candidate = parent / scheme / project.name
            if candidate.is_dir():
                project = candidate
            break
    if not project.is_dir():
        return None

    result = subprocess.run(
        ["/usr/bin/xcodebuild", "-project", str(project), "-scheme", scheme,
         "-configuration", "Release", "-destination", "generic/platform=iOS",
         "-disableAutomaticPackageResolution", "-showBuildSettings", "-json"],
        capture_output=True, text=True,
    )
    if result.returncode:
        return None
    settings = [target["buildSettings"] for target in json.loads(result.stdout)]
    teams = {s.get("DEVELOPMENT_TEAM") for s in settings
             if s.get("PRODUCT_BUNDLE_IDENTIFIER") == bundle_id}
    return teams.pop() if len(teams) == 1 else None


def build_export_options(bundle_id: str, profile_name: str, team_id: str, dry_run: bool) -> bytes:
    return plistlib.dumps({
        "destination": "export" if dry_run else "upload",
        "method": "app-store-connect",
        "signingStyle": "manual",
        "signingCertificate": "Apple Distribution",
        "teamID": team_id,
        "provisioningProfiles": {bundle_id: profile_name},
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=pathlib.Path, help="Path to unsigned .xcarchive")
    parser.add_argument("--export-dir", type=pathlib.Path, help="Export output directory")
    parser.add_argument("--team-id", help="Override the automatically detected Apple Developer Team ID")
    parser.add_argument("--env-file", type=pathlib.Path, default=pathlib.Path.home() / ".appstoreconnect/api-key.env")
    parser.add_argument("--dry-run", action="store_true", help="Sign and export IPA locally without uploading")
    args = parser.parse_args(argv)

    archive = args.archive.resolve()
    export_dir = (args.export_dir or archive.parent / f"export-{archive.stem}").resolve()
    bundle_id = read_archive_bundle_id(archive)

    cfg = load_env(args.env_file.expanduser())
    team_id = args.team_id or cfg.get("ASC_TEAM_ID") or detect_team(archive, bundle_id)
    if not re.fullmatch(r"[A-Z0-9]{10}", team_id or ""):
        parser.error("Cannot resolve signing team. Run from the app checkout or pass --team-id TEAM_ID.")
    local_sha1s = unlock_signing_keychain(cfg["ASC_KEYCHAIN_PATH"], cfg["ASC_KEYCHAIN_PASS"])
    token = make_jwt(cfg["ASC_KEY_ID"], cfg["ASC_ISSUER_ID"], cfg["ASC_KEY_PATH"])
    profile_name = ensure_appstore_profile(token, bundle_id, local_sha1s)

    export_dir.mkdir(parents=True, exist_ok=True)
    plist_path = export_dir.parent / f"{archive.stem}-ExportOptions.plist"
    plist_path.write_bytes(build_export_options(bundle_id, profile_name, team_id, args.dry_run))

    clean_env = {k: v for k, v in os.environ.items() if k not in CLEAN_ENV_DROP}
    clean_env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"

    cmd = [
        "/usr/bin/xcodebuild", "-exportArchive",
        "-archivePath", str(archive),
        "-exportOptionsPlist", str(plist_path),
        "-exportPath", str(export_dir),
        "-authenticationKeyPath", cfg["ASC_KEY_PATH"],
        "-authenticationKeyID", cfg["ASC_KEY_ID"],
        "-authenticationKeyIssuerID", cfg["ASC_ISSUER_ID"],
    ]
    subprocess.run(cmd, env=clean_env, check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
