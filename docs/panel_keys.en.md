# Panel keys, upgrades and rollback

[README](../README.md) · [简体中文](panel_keys.md)

**Version 1.2.0.** A K8pro double press triggered an HA event on hardware. Additional outputs and gateway scenes were tested in firmware replay. Hardware tests for unbinding, restoring and persistence after a gateway power cycle remain open.

**Manual installation.** Download `thinkhome_p9s-1.2.0.zip` from [GitHub Releases](https://github.com/yiios/ha-thinkhome-local/releases/tag/v1.2.0). Use the accompanying `.zip.sha256` to verify the download.

Back up the component and HA storage together. Older versions may reject scene records. Downgrading the component alone can disable the entire binding store. A backup does not revert changes to the gateway.

**You can preview a binding without listening for events, pressing a physical key or starting learning.** There is no learning wizard. A light toggle may produce no HA press event, so silence cannot establish that a gesture is idle. For an existing event, edit the HA automation. No learning, key registration or binding change is needed. Each gesture has one action. Disable rules that could run unexpectedly. Never identify keys by trial presses, toggling lights, unbinding or learning.

## Model support

| Source | Supported features | Limits |
|---|---|---|
| K8pro · 0013 | Set a binding by logical key number and gesture | Logical keys 1–10. Verify single, double, triple, quadruple and long presses separately. The range does not establish the physical layout |
| Wall switch · 0007 | Record input positions and view available reports | Inputs 1–8 are separate from relay outputs. Binding writes are blocked because feedback and local relay effects remain uncertain |
| Subpanels · 0016 | Record an installed subpanel 1–24 and local key 1–8 | Read-only mapping. Logical key = `(subpanel - 1) × 8 + local key`. The first keys of panels 2 and 3 are 9 and 17. The address space does not establish what is installed |
| 0057, wireless, PX and unidentified sources | Use only identifiable information already available | No binding editor. Do not reuse the wired numbering rules |

Physical layout varies. Select only ordinary keys with a known number. The list shows confirmed, usable bindings from this installation. Other settings on the gateway may be missing.

## Set binding directly

The device dialog shows a diagram and a **1.2.0** label. After an upgrade, reload the entire HA page before reopening the dialog. The gateway options use a text-only form.

1. Open **K8pro → Configuration → Panel key settings**. Select an existing binding or choose a key, gesture and action.
2. Choose a local light, an existing scene number or an HA event. Select **Next** to review. **Back** leaves the gateway unchanged.
3. **Save** or **Replace binding** writes just that gesture. An unknown original cannot be restored after replacement.

Local toggle covers verified lighting on P8C, 1P P9C lighting circuits, 4/8-channel dimmers, RGBW color and white outputs, and three-channel switches. Exclude main breakers, sockets and motors. Use **Advanced → Bind P9S scene by number** only for a known scene stored on the gateway. In the gateway form, choose **Advanced · Enter P9S scene number**. The range 1–63 describes possible addresses. Only numbers with valid binding records appear in the list. The integration cannot read scene names or actions. Binding a key does not create or run a scene.

HA actions require an automation. Choose the bound event, copy the YAML draft to a new automation, review and save it in HA.
**Use the gateway only to check records if a request is pending, if you submitted Apply, or if the submission or its outcome is uncertain. Do not retry through either path.** Even “Not sent” can appear after HA has saved evidence locally. Each path can have its own form open. A waiting or unconfirmed-result notice may outlast a request and cannot establish its outcome. Returning or closing the dialog cannot prove that no commands were sent during the session or that a submission was cancelled.

**If the dialog does not open.** Clicking **Press** may show only button activity and guidance. Clicking the row may open HA’s built-in entity details. Neither confirms a binding change. Switch to the gateway form only if the first click failed to open the dialog, you know you have never submitted **Apply** for this change, and no request or outcome is pending. Some older builds offer only the gateway path. Earlier builds may have only the original registration flow.

**Original gateway path.** Open **Settings → Devices & services → ThinkHome Local → the gateway → Configure**. Select only **Panel keys (open registration and calibration, ignoring other changes on this page)**. **Verify that it is checked before submitting.** Submitting with it unchecked may save ordinary operating options. Select the K8pro and check its identity. A single source opens automatically. This menu also contains advanced registration and calibration, original binding verification and restore.

**Set binding directly** appears when editing is available. HA’s native form may preselect the first option in each field. Check the guidance and close the form without submitting a binding. Returning from a gateway preview rebuilds the editor and invalidates the previous confirmation. Reopening direct binding starts a new timer.

Both paths use the same write protections. Read-only mode disables the shortcut. You can still view records through the gateway, and existing automations may still run. Binding changes are also blocked when the device is offline or the gateway is not ready.

**If panels on different gateways share a terminal number**, a registered **Panel key settings** button may still appear available until HA next updates its state for that gateway. It then shows as unavailable. Do not use legacy services or unload the other gateway entry to bypass ownership checks. The [five event fields](#automations-and-gestures) still distinguish the sources of existing events.

**What to check**

- **Check the key number.** You cannot identify a physical key or its current action from preselected values or a light channel. If no physical positions are registered, the form prompts you to check the key number and gesture against the current installation map. Cancel if unsure. A key registered by number alone still shows only a number. Unregistered keys may be in use.
- **Check the position and gesture.** Verified keys may show a page and position or **Multiple pages**. If any page is reserved, the whole key is marked **Reserved** and cannot be edited. For an unverified gesture on an ordinary key, check each page first. Find **Add verified gestures** under gateway options → **Panel keys** → the panel → the key. If the key and gesture are isolated, check the previous outcome. Do not resend.
- **Check the five-minute limit.** The timer starts when the server first generates the form. Previews, refreshes, validation errors and returns to the same device form do not extend it. After cancellation or expiry, reopen only if you know you did not submit **Apply** and no request is pending.
- **Check the language.** Server descriptions and choices use the saved account language. Traditional Chinese (`zh-Hant`), bare `zh` and unsupported languages fall back to English. Device-page buttons and waiting notices use Simplified Chinese for frontend languages starting with `zh` and English otherwise. If the two languages appear together and an action is unclear, exit.


**An unknown action may still be in use.** Only a gesture with no record, history or block qualifies for explicit acceptance of the overwrite risk. Unknown does not mean idle. The integration cannot restore an unrecorded action. To preserve it, go back and verify and record the recoverable original first. Stop if a device is offline, ownership is ambiguous or a built-in function cannot be ruled out.

### Finding a saved binding

Open **Panel key settings** on the panel device page. Choose the logical key, gesture and action, then review the change before confirming. You can set one gesture without learning or registering the whole panel. If the original action is unknown, the integration cannot recover it after the first overwrite.

After gateway confirmation and a successful local save, HA keeps the target and confirmation time separately for each gateway, panel, logical key and gesture. After a restart, open **Gateway options → Panel keys → Panel → Key → Gesture** and check **Last gateway confirmation**. Changes made later with another tool may be missing from this record.

For example, if you bind a double press to an HA event and then change it to a light, the previous action available for restoration is the HA event. The single press has its own record. Restoration goes back one step. Never resend an unconfirmed change. If only the local save failed, retry the save as described below.

### Advanced registration and calibration

**Position labels.** If a page name or position cannot be displayed in full, the key summary hides the positions. In per-page views, **Entry n** gives the registration order for that key only. It cannot identify a physical page, position or key number. Compare the original form values with the installation map. If unsure, exit. To inspect the registration form, close it without checking any boxes or submitting. A registration preview requires physical verification first.

**First physical layout on a K8pro.** The layout and orientation fields start blank when there are no registrations or only logical keys under the protocol placeholder. Use installation records to enter the actual layout and front orientation. Neither field accepts `K8pro logical keys` or `N/A`. Before adding the layout, verify that the panel, layout, wiring and other key actions are unchanged. Other logical key positions remain unverified. This step cannot replace an existing physical layout or override registered physical positions.

A logical entry and a physical position cannot share the same key number. Revoking that key may invalidate its original action record and undo history. Adding the layout cannot restore them. Do not revoke all keys to add a layout. If evidence is missing or anything has changed, exit and verify first.

To record a physical position, select **Registration and calibration → Verify key**. Check the gateway, panel model, firmware and physical number. Record layout, orientation, page, position and logical number using installation records, a verified position record or an unambiguous existing passive report. Verify gestures on each page. If any page uses climate, navigation, mode, combinations or a built-in hold, or the use is unclear, mark the key reserved with a reason. This blocks the entire key. You can still use **Verify ordinary light** or **Verify ordinary light first** separately.

**Keep the single press and add a double press.** On the registered ordinary key, choose **Add verified gestures** for the correct page. Select the verified double press. Device identity, layout, orientation, page, position, key number and evidence source must match. Check **Keep existing** and **Add gestures only** in the preview. Add at least one new gesture. HA records the verification time and evidence source separately for each addition. Older registrations keep their original page evidence. The single press retains its calibration time, action and valid undo history. Verify the current action for the double press separately. It inherits no original action or authorization and cannot revive expired history.

**Do not add a page or revoke the key to add a gesture.** For a key registered by logical number alone, direct binding can add one gesture while preserving earlier verification times. For keys with physical page records, direct binding accepts only gestures verified on every page. To add an actual page, use **Registration and calibration → Verify key**. Review all affected gestures before confirming. Adding a page invalidates verified originals, gateway confirmations and undo history for the entire key.

These steps save evidence locally in HA. After replacement, rewiring, firmware changes or layout changes, discard old previews and recheck affected entries. Use **Revoke**, **Revoke light** or **Revoke original** to correct a record. Revocation can invalidate the original and undo history. It leaves gateway bindings, automations and unresolved operations in place.

## Check the original before writing

**Use the per-gesture editing steps below only in isolated simulations.** Select **panel → key → gesture**. Check the source and date. The integration has no reliable live readback of the full table or an individual binding. Silence, an empty list or an unlit lamp cannot establish that a gesture is unused.

| Situation | What to do |
|---|---|
| No record but a known action, unverified history or changed calibration | Use **Verify existing binding** only with current installation records or reliable independent readback. Record the exact recoverable light or HA event. HA saves **Operator verified** locally. Select **Continue** or return to the gesture to choose a new action separately. History rules out spare registration. Never record a vendor scene or unknown forwarding as an HA event |
| No current record, no history and independently verified idle | Use **Register spare gesture** only if overwriting is acceptable. Select the new action and confirm idle status, loss of any unknown action and application. **Applying writes to the gateway.** Approval is valid once for this user, gesture, target and record version within five minutes. Cancelling, changing the selection or letting approval expire before applying invalidates that approval |
| Operator verified or last gateway confirmation | Independently verify the actual setting again. Only a matching unbind confirmation establishes a previously confirmed unbound state. External changes may be missing |
| Uncertain original or idle status, ambiguous target, conflict or pending operation | Stop. Never reinstall, clear storage or resubmit to resolve uncertainty. For a blocked gesture, see [Conflicts and local verification](#conflicts-and-local-verification) |

**Change or unbind one gesture (isolated simulation only).** Verify lights A and B. Record A as the recoverable original. Return to the gesture and use **Choose new action** to select B. Check the gateway, position, gesture and A → B change. Verify the actual current setting, check the confirmations and select **Apply**. An unchanged action sends nothing. Replace directly. **Unbind this gesture** sends a separate removal request.

**Restore previous (isolated simulation only).** This option is available only when the current and previous settings are valid, usable and different. Independently verify that B is still current and A is still unique and available. Review B → A and confirm again. This is a new write. Restoring a confirmed unbound state removes the binding. First use of a spare gesture has no previous action to restore. Expired history and undo records retired by independent verification cannot be restored. When safe, check the gesture, other gestures, adjacent keys and actual load. Check for old rules before restoring an event.

| Result | Response |
|---|---|
| Cancelled or expired before submitting Apply | Reopen to check permissions, connection, calibration and record changes only if you know you did not submit Apply and nothing is pending |
| Request pending or “Not sent” after submitting Apply | HA may have saved evidence locally. Check the gateway records only. Do not retry |
| Sent, unknown outcome, disconnect, timeout or conflicting report | Stop and retain pending evidence. Independently verify the device. Do not resend, unbind or write back a cached value. Keep affected operations suspended if the result is unclear |
| Local save failed, including after gateway confirmation | Stop writes and follow the steps below. Never resend the device command |
| Gateway confirmed | Verify on site when safe. Stop if other functions changed. Confirmation alone cannot establish load behavior or power-loss persistence |

### Conflicts and local verification

If reports for the same gesture conflict, stop editing, unbinding and restoring even if a matching acknowledgment follows. Check the reason for the block. **Proceed only if exactly one block identifies this key and gesture and you can independently establish its current action.**

1. As an administrator, open the gesture and choose **Independently verify current binding**. Stop if the option is unavailable, a gateway-wide block exists, learning may still be active, an operation or save is pending, or storage has failed. Blocks cannot be cleared in bulk.
2. Select the **actual current action**, a verified lighting output, existing local scene number on this gateway or an HA event. Choose **Current installation records** or **Reliable independent readback** as evidence. Do not enter an idle gesture, an unbound state or a planned action. Lamp state, an empty list, a timeout or a single acknowledgment cannot establish the binding.
3. Check the old record, reason for the block, gesture, exact target and evidence. Confirm that previous undo history will expire, then apply. After successful verification, the old record is for reference only. HA records the current action as **Operator verified** and lifts only this gesture’s block. It sends no device command, creates no gateway confirmation and leaves other blocks intact.

If verification or saving is uncertain or a new conflict appears, stop and check storage and blocks. Resolve unsaved records before any necessary reload, then recheck the block and the actual binding. Any subsequent binding change needs a separate preview and approval. Do not resend a request whose reply could be confused with a late acknowledgment. Silence over time cannot rule that out. If this prevents writing the current action back, keep the current setting. Changing, unbinding and restoring are disabled.

### Local save failures

If you see “Local save unconfirmed,” stop editing bindings and pause affected automations. The result screen and the reopened editor warn that restarting may lose records. **With a pending operation, the integration saves the original result first, then any later conflicts, including those on other keys. You can also retry saving a block when no operation is pending (`pending=false`).** Do not submit a binding change, removal or restore again.

1. **Preserve the evidence and fix storage.** Keep a private record of warnings, the source of the original value, pending operations and blocks. Retain existing backups. Resolve the HA storage problem without reloading the integration to clear the warning.
2. **Retry the local save only.** As an administrator with editing access, go to **Settings → Devices & services → ThinkHome Local → the gateway → Configure**. Select **Panel keys** and verify it is checked before submitting. On the panel list, key list or result screen, select **Retry local save only** and submit. You do not need to select the gesture again. This sends no device commands.
3. **Check the result.** After “Saved locally without resending. Refresh to check.” select **Refresh** in the editor. Check that the storage warning has cleared. Review the original values, pending operations and blocks for the affected key and any other keys involved. Retrying a local save cannot lift a block or confirm an unknown device outcome. Independently verify the actual bindings.
4. **If saving still fails, keep operations suspended.** Once storage recovers, you can retry the local save again. If the option is missing, check the gateway, administrator permissions and global read-only setting, then reopen **Panel keys**. If another tool changed the records, investigate the differences. Never force an overwrite or clear records manually.

**Do not reload the integration, restart HA or roll back to recover an unsaved record.** During normal shutdown, the integration waits for any local save or manual retry in progress. If results or conflict records still need saving and can be retried, it makes at most one additional local retry per shutdown. If storage remains unavailable or fails permanently, operation results and blocks held only in memory may be lost when the process exits.

### Suspended climate mappings

After changing or removing an existing climate mapping, if the device acknowledgment or local save is uncertain, **do not resend the command or try an unbind**. **Retry local save only** saves key records and cannot resume climate forwarding.

1. **Check for suspension.** If the panel has a “面板按键与温控绑定” sensor, open **Developer tools → States** in HA and inspect its `climate_bindings` attribute. Match the row by `panel_route` and `climate_type_name`. With `relay_suspended: true`, HA has paused forwarding for that mapping even if the old target and `bound: true` remain visible. Downloaded diagnostics omit this flag. Its absence does not prove the device operation succeeded.
2. **Verify independently, then correct only the local record.** Confirm the actual mapping and resolve any HA storage errors first. For either service, explicitly set `write_panel: false` (the default writes to the panel). Specify `panel_tid` and `panel_route`, and set `bound_type` to the text in `climate_type_name`. For a verified binding, use `thinkhome_p9s.bind_kswitch_target` with the verified `target_tid`, `target_route` and `direct_connection`. For a confirmed removal, use `thinkhome_p9s.unbind_kswitch_target` to delete the local record. Check that the correct target appears without the flag or that the removed row is gone. If unsure, keep forwarding suspended.
3. If storage remains unavailable after repair, **keep forwarding suspended without retrying the service or writing to the panel**, preserve evidence, resolve unsaved key records first, then reload the integration when safe and compare disk records with the actual mapping before deciding whether a local correction is needed.

## Gateway key diagnostics

Use the diagnostics download for the relevant gateway entry under **Settings → Devices & services → ThinkHome Local**. Inspect the file locally and keep it private.

- When present, `data.gateway_key_reports` groups qualifying gateway reports by logical key and gesture. Counts cover the current observation period and include repeated frames. A count of 65535 means at least that many. An empty list (`[]`) means there are no counts to display. A missing list means the count is unknown.
- `data.gateway_key_observation_ready` must be a boolean. A value of `true` means the integration can count reports at that instant, even before the first frame. A value of `false` requires an empty list. A nonempty list in that case is inconsistent. Some older builds omit this field. If it is missing or has the wrong type, readiness is unknown. The gateway’s general `ready` flag cannot substitute for it.

Observation can be ready in read-only mode. Readiness grants no write permission. Disconnection, a change of host or an ownership conflict can reset counts. Two ready snapshots cannot establish continuity. Counts cannot establish physical key positions, press counts, idle gestures, bindings or action outcomes.

**An empty list does not rule out HA press events.** In offline tests of older builds both with and without the readiness field, a malformed model report caused low-numbered gateway keys to be misclassified as wired presses. The fix passed isolated retesting. The field alone cannot establish whether a build includes the fix. Existing automations may respond even in read-only mode. Avoid using events whose source is uncertain.

## Automations and gestures

**Send HA event** still requires an HA rule. For an existing event select **Existing HA event · Get filter**, then **Read latest press** after a safe, known press. Only a new, unambiguous press since opening the editor qualifies. If no template appears, check the source or listen for `thinkhome_p9s_button_press` in **Developer tools → Events**. Keep all five filters. Listening cannot prevent existing rules from running. A binding acknowledgment does not emit a press. HA, its gateway connection and the target integration must be online. Missed actions are not replayed.

Create a blank automation and paste one complete YAML example for a [light](panel_light.yaml), [script](panel_script.yaml) or [scene](panel_scene.yaml). Replace the target entity and all five event values with the local template. Keep `entry_id`, `coord_id`, `terminal_id` and `gesture_semantic` quoted and `key_num` an integer. Keep identifiers private. Enable only one copy. When safe, verify one press, one matching trace and one action. Check that another gateway with the same terminal number cannot trigger it.

| Press | Raw `gesture` | Legacy `gesture_name` | New `gesture_semantic` |
|---|---:|---|---|
| Single | 1 | single | single |
| Double | 2 | double | double |
| Triple | 3 | long | triple |
| Quadruple | 4 | quad | quad |
| Long | 240 | release | long |

**If lighting controllers on different gateways shared a terminal number before the upgrade**, first disable rules that control their lights directly or through scripts or scenes. Follow [step 3 of Upgrade and rollback](#upgrade-and-rollback) to reselect the affected targets, even if the panels have different numbers and the trigger already uses all five filters.

**Migrate existing rules.** A rule filtering only on `terminal_id`, `key_num` and `gesture_name` can match the same terminal number on another gateway. Disable the old rule. Replace the three trigger fields with the five above, removing `gesture_name` from the filter. Keep the conditions and check every action target. To preserve the behavior of `gesture_name: long`, use `gesture_semantic: triple`. Avoid enabling both copies. In isolation, verify that one intended press matches once and a press from the other gateway does not match.

## Legacy service limits

**Limit legacy key writes and learning to isolated simulations.** The legacy service names remain available. The `bind_panel_key` and `start_panel_key_learning` forms no longer offer curtain route, curtain action or scene number. Check old target types and arguments before upgrading. Keep calls that depend on those targets disabled.

- `bind_panel_key`, `unbind_panel_key` and equivalent wired writes through `set_wall_switch` require an identifiable administrator, writes enabled, unique online ownership, a verified key and a trusted original. Old automations without user context may be refused. Services cannot register spare gestures. Use `switch` for a verified light or `ha_event` without a target terminal or global channel. Wireless bindings and global settings are unavailable. Status and LED operations remain separate.
  - **Gateway selection.** The panel key editor ties its form to the selected gateway. If the form becomes invalid, it will never redirect the write to another gateway. For the legacy key writes above, each call matches the terminal number against currently loaded gateway instances. A disconnected gateway can still match a cached terminal number while its entry remains loaded. If a different gateway becomes the only match, the same parameters may write to the terminal with that number on the other gateway. Recheck the targets of existing scripts that use duplicate terminal numbers. Disable affected scripts if you cannot confirm their targets.
- Legacy service aliases `long` and `长按` still send 3. `release` and `释放` still send 240. Migrate by raw code. Do not pass the new event semantics as legacy arguments. With `wait_ack: false`, a return does not establish confirmation.
- `start_panel_key_learning` requires verified, recoverable settings for every potentially affected key and gesture. Partial registration is insufficient. Learning can overwrite a binding and immediately run an action. `cancel_panel_key_learning` requests exit. Stop if exit is unconfirmed. Raw commands cannot forward families `0x61` or `0x64`.

## Upgrade and rollback

**Resolve storage errors before stopping HA.** After a [local save failure](#local-save-failures), a reload can show `pending=false`, `review_count=0` and no storage error because a block was never saved. Compare the records from before and after the failure and independently verify the actual bindings. Pause upgrades and rollback if you cannot confirm that records are complete and conflicts resolved.

1. **Save a matched backup.** Pause affected automations and check learning, pending writes and conflicts. Save and verify the old component and a full HA backup from the same point in time. Include configuration entries, device and entity registries, automations and hidden `.storage`. Keep backups private.
2. **Upgrade an isolated copy.** Stop the isolated HA instance. Replace only the entire `custom_components/thinkhome_p9s/` folder. Check that `manifest.json` is directly inside. Keep the original entry. Restart and check climate bindings, read-only settings and legacy event codes. Old v1 key records migrate to v2 as unverified history.
3. **Check duplicate terminal numbers by gateway.** In isolated tests, references survived a single-gateway upgrade followed by adding a second gateway with matching terminal numbers. If older records already mixed ownership across gateways, automatic recovery of the original owner is unproven. Open each gateway entry and check its devices, entities, names, disabled states and both device and entity targets in automations. Keep uncertain rules disabled. The five filters identify the event source. Check action targets separately.

   **If lighting controllers on different gateways shared a terminal number before the upgrade**, check the target type saved in each affected action. An old entity target (`target.entity_id`) may now point to a light on the other gateway. An old device target (`target.device_id`) may reach no available lights or control lights on both gateways. An unchanged name or a single automation trace cannot confirm the destination.

   - Keep affected rules disabled. Check each action and any scripts or scenes it calls. Even if no light turns on, remove old targets for the affected terminal, including whole-device references to the original shared device and any devices created by the split. If both device and entity targets were selected, remove both. Keep unrelated targets.
   - **If b5 moved outputs from a disabled shared device to an enabled device on one gateway**, those outputs may have lost the disabled state they inherited. Upgrading cannot restore it automatically. Use a backup or records from before the move to independently verify which outputs should stay disabled, which gateway owns each entity and what the rules target.
   - If entity registration is deferred, verify ownership and the reason for any disabled state. Preserve intentional settings. Once the issue is resolved and reloading is safe, reload the affected gateway entry and recheck the entities. Do not rely on the next report to register them.
   - Check the device and output numbers under the intended gateway entry against your wiring records. Select the individual light entities for the original outputs. Save and reopen the action to confirm that no old device targets or unverified entities remain for those lights. Editing HA actions requires no key rebinding.
   - In the isolated copy, check which gateway and outputs each action actually calls. For example, a single turn-on action should call each intended output once and make no calls to other outputs. Check multi-step scripts and scenes against their original design. Keep the rule disabled if any call is missing, misdirected or uncertain.

4. **Check the table below before rollback.** Preserve a separate full copy of the newer state including calibration, confirmations, pending operations and blocks. Continue only after resolving uncertainty on every gateway and independently verifying the actual settings. Review any other configuration changes a full restore would overwrite.
5. **Restore matching versions.** Stop HA and restore the older component and configuration together. Keep v2 data away from the old component. Restart and recheck climate, duplicate terminal ownership, rules and actual key behavior. For a later upgrade, restore the matching newer component and backup. Recheck calibration and blocks. Migrating v1 again cannot recover newer records. **Software rollback cannot undo gateway writes.**

### Checks before rollback

**Check for [suspended climate mappings](#suspended-climate-mappings) first.** Older versions ignore `relay_suspended` and may resume forwarding to the old target. Do not downgrade while a mapping is uncertain or suspended.

In **Settings → Devices & services → ThinkHome Local**, download diagnostics from each gateway entry’s menu. Inspect `panel_bindings` locally. Keep the file private.

| Check | Required before continuing |
|---|---|
| Pending operation `pending` | `pending` is `false`. If it is `true`, stop rollback and do not resend |
| Unresolved records `blocks` | The diagnostic count `review_count` is `0`. A restart can turn a pending operation into a block, leaving `pending` false while review is still required |
| Storage and learning | Both `storage_error` and `learning_active` are `false`. There is no unconfirmed exit from learning or unresolved external conflict |

A single panel’s `review_required` covers only relevant warnings. Pause rollback and preserve evidence if diagnostics are unavailable, fields are missing or actual behavior contradicts the records. Never clear records manually. The rehearsal script’s `eligible` check screens test copies only. Do not rely on automatic rollback protection.
