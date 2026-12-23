#!/usr/bin/env python3
"""Show the recon results stored in Intune. Reads only, changes nothing.

  read_recon.py --tenant contoso.com                              all Macs
  read_recon.py --tenant contoso.com --device "MacBook-Test"      one Mac (name or serial number)
  read_recon.py --tenant contoso.com --app com.knollsoft.Rectangle   who has this app
"""
import argparse
import sys

import msal
import requests

SCRIPTS = "https://graph.microsoft.com/beta/deviceManagement/deviceCustomAttributeShellScripts"
DEVICES = "https://graph.microsoft.com/beta/deviceManagement/managedDevices"
SCOPES = ["https://graph.microsoft.com/DeviceManagementScripts.Read.All",
          "https://graph.microsoft.com/DeviceManagementManagedDevices.Read.All"]
GRAPH_CLI = "14d82eec-204b-4c2f-b7e8-296a70dab67e"   # Microsoft Graph Command Line Tools


def sign_in(tenant, client_id):
    app = msal.PublicClientApplication(client_id, authority=f"https://login.microsoftonline.com/{tenant}")
    result = app.acquire_token_interactive(SCOPES, prompt="select_account")
    if "access_token" not in result:
        sys.exit(f"Sign-in failed: {result.get('error_description') or result.get('error')}")
    return result["access_token"]


def get_all(url, token, params=None):
    rows = []
    while url:
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=60)
        if not r.ok:
            sys.exit(f"Graph answered {r.status_code}: {r.text[:400]}")
        data = r.json()
        rows += data.get("value", [])
        url, params = data.get("@odata.nextLink"), None    # the next link has the parameters in it
    return rows


def parse(message):
    """'n=2;a=1;b=2@home' -> ([(id, version, in_home)], complete)"""
    head, *entries = (message or "").strip().split(";")
    if not head.startswith("n=") or not head[2:].isdigit():
        return None, False
    apps = []
    for entry in entries:
        bundle_id, _, version = entry.partition("=")
        apps.append((bundle_id, version.removesuffix("@home"), version.endswith("@home")))
    return apps, len(apps) == int(head[2:])


def main():
    p = argparse.ArgumentParser(description="Show the recon results stored in Intune.")
    p.add_argument("--tenant", required=True, help="tenant id or domain")
    p.add_argument("--device", help="only this Mac: its name in Intune or its serial number")
    p.add_argument("--app", help="only this bundle ID")
    p.add_argument("--attribute", default="macpackager recon", help="name of the custom attribute in Intune")
    p.add_argument("--client-id", default=GRAPH_CLI, help="your own app registration, if you use one")
    a = p.parse_args()

    token = sign_in(a.tenant, a.client_id)
    scripts = [s for s in get_all(SCRIPTS, token) if s["displayName"].casefold() == a.attribute.casefold()]
    if len(scripts) != 1:
        sys.exit(f"{len(scripts)} custom attributes are named '{a.attribute}' in Intune, expected 1.")
    states = get_all(f"{SCRIPTS}/{scripts[0]['id']}/deviceRunStates", token, {"$expand": "managedDevice"})

    # The results come with the Mac's name only; the serial number and Entra ID are in the device list.
    macs = {d["id"]: d for d in get_all(DEVICES, token, {
        "$filter": "operatingSystem eq 'macOS'", "$select": "id,deviceName,serialNumber,azureADDeviceId"})}

    shown = 0
    for s in states:
        device = s.get("managedDevice") or {}
        device = macs.get(device.get("id"), device)
        name, serial = device.get("deviceName") or "?", device.get("serialNumber") or "?"
        if a.device and a.device.casefold() not in (name.casefold(), serial.casefold()):
            continue
        apps, complete = parse(s.get("resultMessage"))
        if a.app:
            apps = [x for x in apps or [] if x[0].casefold() == a.app.casefold()]
            if not apps:
                continue
        shown += 1
        print(f"\n{name}  ({serial})  {s.get('runState')}, reported {s.get('lastStateUpdateDateTime')}")
        print(f"  Entra device ID: {device.get('azureADDeviceId') or '?'}")
        if apps is None:
            print(f"  no usable result: {s.get('resultMessage') or s.get('errorDescription') or 'empty'}")
            continue
        for bundle_id, version, in_home in sorted(apps, key=lambda x: x[0].casefold()):
            print(f"  {bundle_id:<45} {version}{'   (user folder)' if in_home else ''}")
        if not complete:
            print("  WARNING: the list was cut off, apps are missing from it")
    if not shown:
        sys.exit("Nothing found. A Mac shows up here after its first run (up to 8 hours).")


if __name__ == "__main__":
    main()
