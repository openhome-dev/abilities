# Bedtime Closeout

**Close the window. Say "Check again."** Hear what changed, what still needs attention, and what couldn't be verified.

Bedtime Closeout reads selected Home Assistant reports when asked. It does not monitor, send alerts, control devices, verify hardware health, or tell you that the house is secure. A fresh check fetches Home Assistant's latest reports; it does not make a sensor take a new reading or prove a physical condition. Unavailable, undated or excessively old readings can't be verified.

## Try it without connecting your home

If the Ability is already installed, look for **Bedtime Closeout** in OpenHome. Enable it and say **"Bedtime security demo."** It uses a fictional house and needs no Home Assistant setup.

If it is not installed, get [Bedtime-Closeout-OpenHome.zip](Bedtime-Closeout-OpenHome.zip) (do not upload the Home Assistant ZIP here). In OpenHome, open **Abilities  Add Custom Ability**, import the OpenHome ZIP, then open **Live Editor**. Use the Ability dashboard to set these triggers: `home security check`, `security rundown`, `leaving home check`, `bedtime security check`, `bedtime closeout`, and `bedtime security demo`.

**First walk-around:** Say "Bedtime security check." Before you step away, say "Give me a minute." After you close a selected window or door, say "Check again." Ask "What remains?" or "Which checks failed?" if you need the last report. Say "Stop" to return to your normal assistant.

## Connect Home Assistant

This is a custom Home Assistant integration. You need access to its configuration files and an existing OpenHome API key. The reference test fixture runs Home Assistant OS 18.4 and Core 2026.12.3. The Container instructions below describe the expected file layout, not tested Container support. The integration runs on the same host as Home Assistant. No separate laptop, Home Assistant token, subscription or router changes are needed. For live checks, keep Home Assistant and its internet connection available.

**Before entering your key:** Bedtime Closeout never changes devices or accesses camera footage. A read sends OpenHome the selected set (1-24 entities), not just a named device: entity IDs, reported states, allowed device class, and Home Assistant report/update timestamps. Camera mode is reduced to availability before transmission, but timestamps can still change. Voice is also processed by OpenHome; this isn't local-only. Comparisons are held in the active check, not kept by the Ability between conversations. The OpenHome API key and pairing secret are stored in Home Assistant's local configuration without add-on encryption; the pairing code is also saved in OpenHome. Keep backups and both values private. Never include them in screenshots or troubleshooting logs.

### 1. Copy the integration and restart Home Assistant

Extract [Bedtime-Closeout-Home-Assistant.zip](Bedtime-Closeout-Home-Assistant.zip), not the OpenHome ZIP. Find the Home Assistant configuration directory, the one containing `configuration.yaml`. If you are unsure where it is, see [Find the configuration directory](https://www.home-assistant.io/docs/configuration/#to-find-the-configuration-directory).

- **Home Assistant OS:** If you already have [Samba share](https://www.home-assistant.io/common-tasks/os/#installing-and-using-the-samba-share-app), open its `config` share. For browser-only access, go to **Settings  Apps  Studio Code Server  Open Web UI** and use **Explorer**. If neither is available, install and start one of these configuration-file apps in Home Assistant first. This adds a step to a fresh Home Assistant OS setup.
- **Home Assistant Container:** On the host, open the directory mounted at `/config`. For example, if your Compose file uses `./ha-config:/config`, use `ha-config` next to that Compose file. Copy to the persistent mount, not to a temporary file inside the container.

Inside that configuration directory, create `custom_components` only if it does not exist. Copy the extracted `custom_components/bedtime_closeout` folder into it without replacing any other integration. Verify the file is at `<configuration directory>/custom_components/bedtime_closeout/manifest.json`. Don't copy the outer ZIP folder or create a second `custom_components` level. If Studio Code Server uploads files one at a time, open the destination `bedtime_closeout` folder before selecting Upload. If its Explorer visually combines `custom_components/bedtime_closeout` into one row, do not assume that row targets the nested folder. Verify each uploaded file is inside `bedtime_closeout`. Create its `translations` subfolder and upload `en.json` there. Keep only one copy of the integration.

[Restart Home Assistant](https://www.home-assistant.io/common-tasks/general/restarting/). Wait for the Home Assistant startup banner to clear; on a slow host, Core may need a few minutes. Then open **Settings  Devices & services  Add integration** and search for **Bedtime Closeout**. If it is missing, check the destination above and look in **Settings  System  Logs** before copying again.

### 2. Select devices and enter the API key

In OpenHome, open **Settings  API Keys**. Copy the **OpenHome API Key**, not an OpenAI key and not the pairing code. In Home Assistant, open **Bedtime Closeout** from **Add integration**. Under **Devices to include**, start with one lock or an actual door/window contact whose status you can check in Home Assistant. Select a lock and a separate contact if you need both "locked" and "closed." Choose a contact identified as a door or window. The setup does not accept new devices marked only as generic "Opening". Paste the OpenHome API key and submit.

### 3. Copy the pairing code into OpenHome

Leave **Pair with OpenHome** open in Home Assistant. Copy the complete code, including both colons: `ha:<client>:<secret>`. In a separate OpenHome tab, go to **Settings  API Keys  + Add  Add Third Party Key**. Enter `HomeSecurityBridge` as the name, the copied code as the key, and `https://www.home-assistant.io/` as the provider link. Select **Add**. Only one `HomeSecurityBridge` can be used per OpenHome profile. If there is already a key with that name, do not overwrite it unless you mean to disconnect or replace that same Home Assistant installation. Then return to Home Assistant and submit the pairing screen to create the integration. Do not enter IDs in `HomeSecurityDevices` for this setup.

If the integration already exists but you need the code again, open **Bedtime Closeout  Configure  Show pairing code**. If you closed setup before creating the integration, start again and use the newly displayed code.

### 4. Verify the first spoken reading

Say **"Bedtime security check"** in OpenHome. Compare the spoken reading against Home Assistant. Spoken names use the entity ID (for example, `binary_sensor.kitchen_window` becomes "kitchen window") and may differ from the friendly name. If safe, say **"Give me a minute"** before stepping away, manually change one test contact, wait for Home Assistant to show it, and say **"Check again"** in the same check. The ordinary listening window is up to 38 seconds; an explicit hold allows up to 70 seconds, once per check and within the session limit. If it has already ended, say **"Bedtime security check"** to start fresh without the earlier comparison.

Example: "Kitchen window now reports closed. One selected issue remains: the garage door is still open."

- **Connection shows off:** Home Assistant hasn't opened the relay connection. Check that the host is online and the integration is loaded.
- **Connection shows on but the check fails:** **Bedtime Closeout OpenHome connection** only means the relay socket opened. It does not verify the OpenHome API key, the pairing code, a paired read, or any device state. Compare the complete code again via **Configure  Show pairing code**. To replace the account key, choose **Reconfigure** in the integration's three-dot menu, then try a new spoken check.
- **Only one reading is missing:** Check that the entity still exists and reports in Home Assistant. If it was renamed or replaced, use **Configure  Change devices**. This doesn't require a new code.

**Replace a compromised pairing code:** Reconfigure replaces the OpenHome API key, not the pairing secret. To replace the pairing code, remove and re-add the Home Assistant integration, then update only the third-party key for that same installation. Do not reuse or share the old code.

**Remove Bedtime Closeout:** Remove the integration in Home Assistant, remove only the `bedtime_closeout` folder you copied, then restart Home Assistant. Remove the `HomeSecurityBridge` third-party key from OpenHome only if it belongs to the installation you are removing. The fictional demo still works.
