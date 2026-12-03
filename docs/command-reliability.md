# OmniBreeze command reliability test build

This build addresses [issue #16](https://github.com/abdoomaster/OmniBreeze-HomeAssistant/issues/16). It uses the existing `omnibreeze` integration domain, config entry, and entity and device identifiers. Install the files through Samba to try the build independently of HACS.

## Back up

1. Create a manual backup in **Settings → System → Backups**. Include Home Assistant and wait for it to finish. [Home Assistant backup instructions](https://www.home-assistant.io/common-tasks/general/backups/)
2. In Windows File Explorer, open your existing Samba configuration share and copy `custom_components\omnibreeze` to a dated folder on your PC. Check that the copy includes `manifest.json`, `api.py`, and the other original files. Use this copy for a quick rollback.
3. Record the current OmniBreeze options and the entity IDs you use in dashboards and automations. If a fan exhibits the issue before deployment, make a note of the action and how many times you had to send it.

## Deploy over Samba

1. Extract the manual-deployment ZIP on your PC. If you are using GitHub instead, download the source from the fork’s `command-reliability` branch and find `custom_components/omnibreeze/` inside the extracted repository.
2. Pause any automations that might control the fans during the file swap and restart. In the Samba share, replace the entire existing `custom_components\omnibreeze` directory with the extracted directory of the same name. Keep spare copies outside `custom_components`. The target layout is `<config>\custom_components\omnibreeze\manifest.json`, with `command.py` beside it and `translations\en.json` below it.
3. Leave the integration installed and keep its existing configuration entry. Leave `.storage`, credentials, dashboards, and automation definitions in place. Skip OmniBreeze updates and redownloads in HACS while testing because they can replace the files.
4. Restart Home Assistant Core using **Settings → System → power icon → Restart Home Assistant**. [Home Assistant restart instructions](https://www.home-assistant.io/common-tasks/general/restarting/)
5. Open **Settings → Devices & services → OmniBreeze Fan → Configure**. Confirm **Maximum command attempts** appears and defaults to **10**. Visiting this form is enough to check deployment. The existing entry works with the default, and saving an option reloads the entry. The test build keeps the upstream manifest version, so the presence of this option is the easiest way to identify it.

## Physical test checklist

Enable debug logging from the OmniBreeze integration menu before testing. For each test, record the fan, requested action, what the fan physically did, what HA displayed, and the attempt count and duration from the log.

- [ ] Confirm the existing device and entity IDs, dashboard cards, and automation references still resolve after the restart.
- [ ] From Home Assistant send on and off, then repeat the action that originally needed five or six presses. Send each action once and allow its retries to finish. Confirm a successful action stops after the matching acknowledgment and state report.
- [ ] Select a speed while off. Confirm the fan turns on at that speed. Change speeds while on and check the supported speed range for each fan model. Verify the command does not reset a running countdown or produce unexpected beeps.
- [ ] Toggle oscillation, sound, and the display. Try each supported mode and start and cancel a countdown. Compare the physical behavior with the HA state.
- [ ] Use the physical remote to change power, then immediately issue the opposite request from HA before its dashboard catches up. Try both directions. Confirm HA sends the requested command.
- [ ] Send overlapping actions to the same fan from two entity platforms and check that the second starts after the first finishes. With two fans, send commands to both and check that the second fan can start while the first is still confirming.
- [ ] Temporarily set **Maximum command attempts** to **2**. Unplug just one fan and send a command targeting it. If HA still accepts the action, expect a service error after two attempts or the deadline. If HA already marks the entity unavailable, reconnect the fan and repeat by unplugging it immediately before sending the command. Confirm the other fan can still respond. Reconnect the fan and restore the original attempt limit.
- [ ] Re-enable any paused automations and turn off integration debug logging. Keep a short log excerpt that shows the command attempts and result for any discrepancy.

## Roll back

Move the test `omnibreeze` directory out of `custom_components`, copy the original folder from your PC back into the same place, and restart Home Assistant Core. Check that the original entities and one known-working control return. Any saved test-only attempt limit is ignored by the original build. Use the manual Home Assistant backup if a folder restore does not recover the original setup.

## Changes under review

- The old path accepted the first MQTT PUBLISH it saw as success, including unrelated traffic. An expired response loop could also return normally. The new QoS 1 PUBLISH clears RETAIN and waits for the MQTT PUBACK with the outbound packet identifier on that connection. [MQTT 3.1.1 specification](https://docs.oasis-open.org/mqtt/mqtt/v3.1.1/mqtt-v3.1.1.html)
- PUBACK confirms broker receipt. The integration then reads that fan’s business attributes and requires explicit matching values for the requested controls. It polls briefly for delayed cloud updates. The REST endpoint can still report cached values and the original binary command path has no verified device-level acknowledgment format. Physical testing is required to check that the fan actually acted.
- Power and oscillation requests always publish even if a previous cloud report would have skipped them. A positive speed request sends speed followed by explicit power-on and verifies both, including when the previous power report was stale.
- The attempt limit includes the initial attempt. Retry delays start at 150 ms and cap at 350 ms. The HA action has a 35-second overall deadline, including its wait for the fan’s lock. Each retry has its own shorter MQTT and state verification windows. A connection or query still unwinding at the deadline keeps the fan’s lock until it exits, so a later command cannot overtake it.
- Attempts and verification results are logged at debug level without authentication material. Unconfirmed actions raise a Home Assistant service error. Existing automatic sound muting is best effort and its failure cannot turn a confirmed primary command into an error.

### Automated tests

Run the suite in a Python environment with Home Assistant Core and the integration dependencies installed.

```text
python -m pip install homeassistant "httpx[http2]" websocket-client pycryptodome
python -m unittest discover -s tests -v
```

**Result:** 24 tests passed with Python 3.12.10 and Home Assistant Core 2025.1.4. MQTT and REST are mocked. The suite covers matching and missing ACKs, unrelated traffic, connection, authentication and state-read failures, stale and delayed state, retry limits and deadlines, reported-state mappings, Home Assistant option validation, and command serialization across fans and platforms.

Proposed pull request title: Improve command reliability with acknowledgment validation and automatic retries.
