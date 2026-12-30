// The device page can load without HA's integrations dialog bundle. Keep all
// choices, navigation, authorization and writes in the existing options flow.
(() => {
  const base = "config/config_entries/options/flow";
  const domain = "thinkhome_p9s";
  let active;

  function chinese(hass) {
    return (hass.language || hass.locale?.language || "").startsWith("zh");
  }

  function source(page, card, entity) {
    const device = location.pathname.match(/^\/config\/devices\/device\/([^/]+)\/?$/)?.[1];
    if (!device || page.deviceId !== device || !card.isConnected) return;
    const row = card.entities?.find(item => item.entity_id === entity);
    const state = page.hass?.states?.[entity];
    const entry = state?.attributes?.thinkhome_panel_entry;
    if (row?.device_id === device && row.platform === domain && !row.disabled_by &&
        row.entity_category === "config" && row.unique_id?.endsWith("_panel_key_settings") &&
        typeof entry === "string" && entry && row.config_entry_id === entry &&
        state.state !== "unavailable") return { device, entry };
  }

  // HA's row can consume touchend and emit a tap instead of a click.
  function activate(event) {
    if (event.type === "action" && event.detail?.action !== "tap") return;
    const path = event.composedPath();
    const find = tag => path.find(node => node.localName === tag);
    const page = find("ha-config-device-page");
    const card = find("ha-device-entities-card");
    const entity = find("hui-button-entity-row")?._config?.entity;
    if (!page || !card || !entity?.startsWith("button.")) return;
    const origin = source(page, card, entity);
    if (!origin) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!active) openSettings(page, card, entity, origin);
    else if (!active.dialog.open && active.pending && page.isConnected) {
      // Describe this click. HA owns the toast lifetime, independent of the request.
      const zh = chinese(page.hass);
      const message = active.pending === "opening"
        ? (zh ? "上次打开未完，本次未开新窗口。"
          : "Previous open was pending. No new window.")
        : (zh ? "结果未确认，请核对集成配置，勿重复提交。"
          : "Unconfirmed. Check integration. Don't resend.");
      page.dispatchEvent(new CustomEvent("hass-notification", {
        bubbles: true, composed: true,
        detail: { id: "thinkhome-panel-settings-pending", message, dismissable: true },
      }));
    }
  }

  document.addEventListener("click", activate, true);
  document.addEventListener("action", activate, true);

  function node(tag, text) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function openSettings(page, card, entity, { device, entry }) {
    const hass = page.hass;
    const zh = chinese(hass);
    const dialog = node("dialog");
    const heading = node("h2", zh ? "按键功能设置" : "Panel key settings");
    const content = node("div", zh ? "正在打开…" : "Opening…");
    const close = node("button", zh ? "关闭" : "Close");
    dialog.id = "thinkhome-panel-settings";
    dialog.setAttribute("aria-label", heading.textContent);
    dialog.append(node("style", `
      #thinkhome-panel-settings {
        box-sizing: border-box; width: min(29rem, 94vw); max-height: 91vh; max-height: 91dvh; padding: 20px; border: 0; border-radius: 16px;
        color: var(--primary-text-color, CanvasText); background: var(--card-background-color, Canvas);
        line-height: 1.5; overflow-wrap: anywhere;
      }
      #thinkhome-panel-settings::backdrop { background: rgb(0 0 0 / 45%); }
      #thinkhome-panel-settings h2 { margin: 0 0 12px; font-size: 1.3rem; }
      #thinkhome-panel-settings p { white-space: pre-wrap; }
      #thinkhome-panel-settings label { display: block; margin: 12px 0; }
      #thinkhome-panel-settings :is(select, button) {
        min-height: 42px; font: inherit; border-radius: 8px; padding: 6px 12px;
        background: transparent; color: inherit; border: 1px solid var(--divider-color, GrayText);
      }
      #thinkhome-panel-settings input[name=scene_number] { display:block; margin-top:8px; width:100%; padding:10px; font:inherit; box-sizing:border-box; }
      #thinkhome-panel-settings select { display: block; width: 100%; margin-top: 4px; }
      #thinkhome-panel-settings { --th-accent: #e88616; --th-ink: #733c00; }
      #thinkhome-panel-settings .th-section { display:flex; justify-content:space-between; align-items:center; margin-top:12px; }
      #thinkhome-panel-settings .th-section button { border:none; font-weight:600; }
      #thinkhome-panel-settings :is(select, textarea) { min-width: 0; max-width: 100%; box-sizing: border-box; text-overflow: ellipsis; }
      #thinkhome-panel-settings [hidden] { display: none; }
      #thinkhome-panel-settings .th-pair { display:grid; grid-template-columns: minmax(0,1fr) minmax(0,1fr); gap: 12px; }
      #thinkhome-panel-settings .th-pair label { margin-bottom: 0; }
      #thinkhome-panel-settings .th-binding { text-align:left; width:100%; margin:6px 0; padding:9px; font-size: .93rem; }
      #thinkhome-panel-settings .th-path { display:flex; position:relative; justify-content:space-around; padding:14px 0; background:#fff7ea; color:var(--th-ink); border-radius:14px; }
      #thinkhome-panel-settings .th-path::before { content:""; position:absolute; top:34px; width:64%; border-top:2px dotted #ebb567; }
      #thinkhome-panel-settings .th-path span { position:relative; display:grid; justify-items:center; gap:4px; width:33%; }
      #thinkhome-panel-settings .th-icon { width:38px; height:38px; border:1px solid #d37a14; border-radius:10px; display:grid; place-items:center; background:white; box-shadow:0 0 0 5px #fff7ea; }
      #thinkhome-panel-settings .th-icon svg { width:28px; height:28px; stroke:currentColor; stroke-width:1.6; stroke-linejoin:round; stroke-linecap:round; fill:none; }
      #thinkhome-panel-settings .th-1 { background:#ffb54b; border-radius:50%; }
      #thinkhome-panel-settings .th-path small { text-align:center; }
      #thinkhome-panel-settings .th-ok { margin:16px auto; font-size:2rem; width:56px; line-height:56px; color:var(--th-accent); border:2px solid; border-radius:50%; text-align:center; }
      #thinkhome-panel-settings button { cursor:pointer; }
      #thinkhome-panel-settings form { display:flow-root; }
      #thinkhome-panel-settings .th-primary, #thinkhome-panel-settings button[type=submit] { float:right; border:0; background:#ffb54b; color:#432600; font-weight:600; min-width:42%; border-radius:24px; }
      #thinkhome-panel-settings button:disabled { opacity:.6; }
      #thinkhome-panel-settings > button { border:0; width:100%; margin-top:8px; }
      #thinkhome-panel-settings details { padding:10px; border:1px solid var(--divider-color,GrayText); border-radius:10px; margin:10px 0; }
      #thinkhome-panel-settings summary { cursor:pointer; }
      #thinkhome-panel-settings textarea { display:block; width:100%; margin:8px 0; }
      #thinkhome-panel-settings form > small { display:block; margin:0 0 14px; }
      #thinkhome-panel-settings a { color:var(--primary-color,#0369a1); }
    `), heading, content, close);

    const session = { dialog, pending: null };
    let flow, localize;
    const text = (key, params) => localize("component." + domain + ".options." + key, params);
    const events = ["popstate", "location-changed", "pagehide"];
    function finish() {
      dialog.onclose = null;
      dialog.close();
      dialog.remove();
      for (const name of events) window.removeEventListener(name, finish);
      // Don't race a pending POST. Even closing during creation must clean up
      // the id returned by that request, never an id supplied by a later step.
      if (session.pending) return;
      if (active === session) active = undefined;
      if (flow) {
        hass.callApi("DELETE", base + "/" + encodeURIComponent(flow)).catch(() => {});
        flow = undefined;
      }
    }

    const t = (cn, en) => zh ? cn : en;
    function button(title, click) {
      const item = node("button", title);
      item.type = "button";
      item.onclick = click;
      return item;
    }

    function diagram(form) {
      const path = node("div");
      path.className = "th-path";
      // Schematic only. Physical key counts and positions vary by installation.
      const glyphs = {
        panel: "M4 2h16v20H4z M7 5h10v6H7z M8 15h8 M8 18h8",
        gateway: "M3 10h18v9H3z M6 15h.5 M10 15h.5 M15 15h3 M7 6q5-5 10 0 M10 8q2-2 4 0",
        light: "M9 17c0-4-4-4-4-9a7 7 0 0 1 14 0c0 5-4 5-4 9z M9 20h6 M11 22h2 M12 17v-6l-2-2 M12 11l2-2",
        scene: "M3 3h7v7H3z M3 14h7v7H3z M14 14h7v7h-7z M17 2v8 M13 6h8",
        ha: "M2 11 12 2l10 9 M5 9v12h14V9 M12 21V9 M12 16l4-4 M12 18l-4-4",
        device: "M4 6h16v15H4z M8 6V3h8v3 M12 10v4 M9 12a4 4 0 1 0 6 0",
      };
      const labels = [t("开关面板", "Panel"), t("P9S 网关", "P9S"), t("控制对象", "Action")];
      for (const [index, title] of labels.entries()) {
        const item = node("span");
        const icon = node("i");
        icon.className = "th-icon th-" + index;
        icon.setAttribute("aria-hidden", "true");
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("viewBox", "0 0 24 24");
        const outline = document.createElementNS(svg.namespaceURI, "path");
        outline.setAttribute("d", [glyphs.panel, glyphs.gateway, glyphs.device][index]);
        svg.append(outline);
        icon.append(svg);
        item.append(icon, node("small", title));
        path.append(item);
      }
      form.append(path);
      return (type, gesture) => {
        path.firstChild.lastChild.textContent = gesture || labels[0];
        path.lastChild.querySelector("path").setAttribute("d", glyphs[type] || glyphs.device);
        path.lastChild.lastChild.textContent = {
          ha: t("HA 联动", "HA event"), scene: t("本地场景", "Scene"), light: t("照明开关", "Lighting"),
        }[type] || labels[2];
      };
    }

    function select(title, options) {
      const label = node("label", title);
      const input = node("select");
      input.required = true;
      input.add(new Option(t("请选择", "Choose…"), ""));
      for (const [value, name] of options) input.add(new Option(name, value));
      input.value = "";
      label.append(input);
      return { label, input };
    }

    // Build an editable draft only. HA owns automation storage and execution.
    function automation(form, trigger) {
      const details = node("details");
      details.append(node("summary", t("设置 HA 联动", "Set up an HA automation")));
      const actions = {
        scene: [["turn_on", t("执行场景", "Activate scene")]],
        script: [["turn_on", t("运行脚本", "Run script")]],
        cover: [["open_cover", t("打开", "Open")], ["stop_cover", t("停止", "Stop")], ["close_cover", t("关闭", "Close")]],
        climate: [["turn_on", t("开启", "On")], ["turn_off", t("关闭", "Off")]],
        light: [["toggle", t("切换", "Toggle")], ["turn_on", t("开启", "On")], ["turn_off", t("关闭", "Off")]],
      };
      const choices = [];
      const names = new Map();
      const groups = {scene: t("场景","Scenes"), script: t("脚本","Scripts"), cover: t("窗帘","Covers"),
        climate: t("温控","Climate"), light: t("灯光","Lights")};
      for (const [id, state] of Object.entries(page.hass.states)) {
        const domain = id.split(".")[0];
        if (!Object.hasOwn(actions, domain) || !/^[a-z]+\.[a-z0-9_]+$/.test(id)) continue;
        for (const [action, title] of actions[domain]) {
          const mask = { open_cover: 1, close_cover: 2, stop_cover: 8, turn_on: 128, turn_off: 64 }[action];
          if (["cover", "climate"].includes(domain) && !(state.attributes.supported_features & mask)) continue;
          const name = (state.attributes.friendly_name || id) + " · " + title;
          names.set(name, (names.get(name) || 0) + 1);
          choices.push({domain, name, id, action});
        }
      }
      const {input, label} = select(t("执行动作", "Action"), []);
      for (const [kind, title] of Object.entries(groups)) {
        const group = node("optgroup");
        group.label = title;
        for (const {domain, name, id, action} of choices) {
          if (domain === kind) group.append(new Option(names.get(name) > 1 ? name + " (" + id + ")" : name, id + "/" + action));
        }
        if (group.childElementCount) input.append(group);
      }
      input.required = false;
      const code = node("textarea");
      code.setAttribute("aria-label", "YAML");
      code.readOnly = true;
      code.rows = 6;
      function update() {
        const [id, action] = input.value.split("/");
        code.value = id ? "alias: " + JSON.stringify(t("面板按键 · ", "Panel key · ") + input.selectedOptions[0].text)
          + "\ntrigger:\n  - " + trigger.replaceAll("\n", "\n    ")
          + "\naction:\n  - service: " + id.split(".")[0] + "." + action + "\n    target:\n      entity_id: " + id
          : trigger;
      }
      input.onchange = () => { update(); copy.textContent = t("复制 YAML", "Copy YAML"); };
      update();
      const copy = button(t("复制 YAML", "Copy YAML"), async () => {
        try {
          await navigator.clipboard.writeText(code.value);
          copy.textContent = t("已复制", "Copied");
        } catch { code.select(); }
      });
      const link = node("a", t("新建自动化", "New automation"));
      link.href = "/config/automation/edit/new";
      link.target = "_blank";
      link.rel = "noopener";
      details.append(label, node("p", t("选好动作后，复制到新自动化的「以 YAML 编辑」并保存。不选动作时只复制触发条件。",
        "Choose an action and paste into a new automation in YAML mode. Without an action, only the trigger is copied.")), code, copy, " ", link);
      form.append(details);
    }

    function render(result) {
      const step = result.step_id;
      const direct = step === "panel_direct";
      const review = step === "panel_review";
      if (!direct && !review && step !== "panel_scene" && step !== "panel_result") throw Error();
      const meta = result.description_placeholders;
      const label = key => text("step." + step + "." + key, { detail: meta.detail });
      if (!meta.detail || !label("description")) throw Error();
      const form = node("form");
      form.autocomplete = "off";
      const schema = new Map(result.data_schema.map(field => [field.name, field]));
      const choice = schema.get("choice");
      if (schema.size !== result.data_schema.length || choice?.type !== "select") throw Error();
      const options = choice.options;
      const fields = new Map();
      function send(data) {
        if (session.pending || !dialog.open || !form.isConnected) return;
        for (const el of form.elements) el.disabled = true;
        post(data);
      }
      form.onsubmit = event => event.preventDefault();
      heading.textContent = label("title");
      close.textContent = t("关闭", "Close");
      close.classList.remove("th-primary");
      if (direct) {
        heading.textContent += " · 1.2.1";
        const draw = diagram(form);
        form.append(node("p", label("description")));
        const rows = JSON.parse(meta.bindings || "[]");
        const labels = new Map(options);
        const scenes = JSON.parse(meta.scenes);
        const existing = node("div");
        form.append(existing);
        if (rows.length) existing.append(node("strong", t("已绑定的按键", "Bound keys")));
        for (const [key, gesture, id] of rows) {
          const title = schema.get("gesture").options.find(([value]) => value === gesture)?.[1];
          if (!title || !labels.has(id)) continue;
          const row = button(t("第" + key + "键", "Key " + key) + " · " + title + " → " + labels.get(id), () => {
            fields.get("number").value = key;
            fields.get("gesture").value = gesture;
            target.input.value = id;
            target.input.onchange();
            target.input.focus();
          });
          row.className = "th-binding";
          existing.append(row);
        }
        const section = node("div");
        section.className = "th-section";
        section.append(node("strong", t("添加绑定", "Add binding")));
        form.append(section);
        if (result.errors?.base) form.append(node("p", text("error." + result.errors.base)));
        const pair = node("div");
        pair.className = "th-pair";
        for (const name of ["number", "gesture"]) {
          const field = select(label("data." + name), schema.get(name).options);
          field.input.name = name;
          fields.set(name, field.input);
          pair.append(field.label);
        }
        form.append(pair);
        const targets = options.filter(([id]) => !scenes[id] && id !== meta.event_id && id !== meta.manual_scene_id);
        if (!labels.has(meta.event_id)) throw Error();
        const target = select(label("data.choice"), [[meta.event_id,
          t("HA 联动 · 窗帘、温控、场景等", "HA event · covers, climate, scenes…")]]);
        const local = node("optgroup");
        local.label = t("网关直控 · 开关灯", "Local lighting · toggle");
        for (const [id, title] of targets) local.append(new Option(title, id));
        if (local.childElementCount) target.input.append(local);
        const recorded = node("optgroup");
        recorded.label = t("曾绑定的 P9S 场景", "Previously bound P9S scenes");
        for (const id of Object.keys(scenes)) recorded.append(new Option(labels.get(id), id));
        if (recorded.childElementCount) target.input.append(recorded);
        target.input.name = "choice";
        const help = node("small");
        const next = node("button");
        function refresh() {
          const id = target.input.value;
          const key = fields.get("number").value;
          const gesture = fields.get("gesture");
          const current = rows.find(([n,g]) => key === n && gesture.value === g)?.[2];
          const event = id === meta.event_id;
          const scene = Boolean(scenes[id]);
          const same = current && current === id;
          section.firstChild.textContent = current ? t("修改绑定", "Edit binding") : t("添加绑定", "Add binding");
          help.textContent = event ? t("按键发送 HA 事件，联动动作由 HA 自动化执行。", "Use HA for covers, climate, lights or scenes.")
            : scene ? t("请核对这个编号在 P9S 中的实际动作。", "Choose a scene already set up on this gateway.")
            : id ? t("切换灯光开关，HA 离线也能使用。", "Toggle locally, even when HA is offline.") : "";
          const title = gesture.value ? gesture.selectedOptions[0].text : "";
          draw(event ? "ha" : scene ? "scene" : id ? "light" : "",
            key ? [t("第" + key + "键", "Key " + key), title].filter(Boolean).join(" · ") : title);
          next.textContent = same ? (event ? t("设置 HA 联动", "Set up automation") : t("查看绑定", "View binding")) : t("下一步", "Next");
        }
        target.input.onchange = refresh;
        for (const field of fields.values()) field.onchange = refresh;
        refresh();
        form.append(target.label, help);
        const submitKey = choice => {
          for (const el of fields.values()) if (!el.reportValidity()) return;
          send({number: fields.get("number").value, gesture: fields.get("gesture").value, choice});
        };
        if (meta.manual_scene_id && labels.has(meta.manual_scene_id)) {
          const advanced = node("details");
          advanced.append(node("summary", t("高级设置", "Advanced")));
          advanced.append(node("p", t("已知 P9S 场景编号时，可直接按编号绑定。", "Use a known scene number on P9S.")));
          advanced.append(button(t("按编号绑定 P9S 场景", "Bind P9S scene by number"), () => submitKey(meta.manual_scene_id)));
          form.append(advanced);
        }
        if (rows.length) section.append(button(t("重选", "Reset"), () => {
          form.reset();
          target.input.onchange();
          fields.get("number").focus();
        }));
        next.type = "submit";
        form.append(next);
        form.onsubmit = event => {
          event.preventDefault();
          if (!form.reportValidity()) return;
          submitKey(target.input.value);
        };
      } else if (step === "panel_scene") {
        if (!schema.has("scene_number") || meta.scene_preview_id === meta.direct_form_id ||
            ![meta.scene_preview_id, meta.direct_form_id].every(id => options.some(([key]) => key === id))) throw Error();
        const number = node("input");
        number.name = "scene_number";
        number.inputMode = "numeric";
        number.pattern = "[1-9]|[1-5][0-9]|6[0-3]";
        number.maxLength = 2;
        number.required = true;
        const prompt = node("label", label("data.scene_number"));
        prompt.append(number);
        form.append(node("p", label("description")), prompt);
        if (result.errors?.base) form.append(node("p", text("error." + result.errors.base)));
        form.append(button(t("返回", "Back"), () => send({choice: meta.direct_form_id})));
        const preview = node("button", t("下一步", "Next"));
        preview.type = "submit";
        form.append(preview);
        form.onsubmit = event => {
          event.preventDefault();
          if (form.reportValidity()) send({choice: meta.scene_preview_id, scene_number: number.value});
        };
      } else if (review) {
        if (options.length !== 2 || meta.submit_id === meta.direct_form_id ||
            ![meta.submit_id, meta.direct_form_id].every(id => options.some(([key]) => key === id)) || !schema.has("logical") ||
            schema.has("overwrite") === schema.has("current")) throw Error();
        form.append(node("p", label("description")));
        const overwrite = schema.has("overwrite");
        for (const [name, spec] of schema) {
          if (name === "choice" || name === "overwrite") continue;
          if (spec.type !== "boolean" || !["logical", "ordinary_light", "current", "existing_scene"].includes(name)) throw Error();
          const line = node("label");
          const check = node("input");
          check.type = "checkbox";
          check.name = name;
          check.required = true;
          check.checked = false;
          fields.set(name, check);
          line.append(check, " " + label("data." + name));
          form.append(line);
        }
        const back = button(t("返回修改", "Back"), () => send({choice: meta.direct_form_id}));
        // Only this explicit button can authorize overwriting an unknown value.
        const apply = button(overwrite ? t("确认覆盖", "Replace binding") : t("保存", "Save"), () => {
          if (!form.reportValidity()) return;
          const data = {choice: meta.submit_id};
          for (const [name, check] of fields) data[name] = check.checked;
          if (overwrite) data.overwrite = true;
          send(data);
        });
        apply.className = "th-primary";
        form.append(back, apply);
      } else {
        if (meta.outcome || meta.failure) {
          const icon = node("div", meta.failure ? "×" : "✓");
          icon.className = "th-ok";
          form.append(icon);
          heading.textContent = meta.failure ? t("绑定未完成", "Binding incomplete") : meta.outcome === "confirmed" ? t("绑定成功", "Binding saved") : t("已绑定", "Already bound");
        }
        form.append(node("p", meta.trigger ? t("按键会向 HA 发送事件。可继续设置联动。", "The key sends an HA event. You can now add an automation.") : label("description")));
        if (meta.trigger) {
          try {
            automation(form, meta.trigger);
            if (meta.outcome === "unchanged") form.querySelector("details").open = true;
          } catch { form.append(node("pre", meta.trigger)); }
        }
        const retry = options.find(([key]) => key === meta.retry_id);
        if (retry) form.append(button(retry[1], () => send({choice: meta.retry_id})));
        close.textContent = t("完成", "Done");
        close.classList.add("th-primary");
      }
      content.replaceChildren(form);
      dialog.scrollTop = 0;
    }
    async function post(data) {
      session.pending = flow ? "action" : "opening";
      try {
        if (!flow) localize = await hass.loadBackendTranslation("options", domain);
        const current = source(page, card, entity);
        if (!dialog.open || current?.device !== device || current.entry !== entry) return finish();
        const path = flow ? base + "/" + encodeURIComponent(flow)
          : base + "?thinkhome_panel=" + encodeURIComponent(device);
        const result = await hass.callApi("POST", path, data);
        if (result.handler !== entry || (flow && result.flow_id !== flow)) throw Error();
        if (result.type === "abort") {
          flow = undefined;
          if (result.reason === "panel_done") return finish();
          content.textContent = text("abort." + result.reason) || text("abort.panel_changed");
          return;
        }
        if (result.type !== "form" || typeof result.flow_id !== "string" || !result.flow_id) throw Error();
        const initial = !flow;
        flow = result.flow_id;
        if (initial && result.step_id !== "panel_direct") throw Error();
        if (dialog.open) render(result);
      } catch {
        if (session.pending === "opening") content.textContent = t("暂时无法打开，请刷新设备页后再试。", "Refresh the device page and try again.");
        else content.textContent = zh ? "无法确认结果，请到集成配置核对，勿重复提交。"
          : "Unable to confirm the result. Check the integration options. Do not resubmit.";
      } finally {
        session.pending = null;
        if (!dialog.open) finish();
      }
    }

    close.onclick = dialog.onclose = finish;
    document.body.append(dialog);
    dialog.showModal();
    active = session;
    for (const name of events) window.addEventListener(name, finish);
    post({ handler: entry });
  }
})();
