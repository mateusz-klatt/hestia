import {
  setAssistantChannelMode,
  setAssistantMultiChannel,
  type AssistantChannelMode,
} from "./api/client";
import type { AssistantDevices, DeviceInfo } from "./api/types";
import { t } from "./i18n";
import { labelsOf, type InactiveOutcome, type InactiveTarget } from "./inactive";

export type AssistantTargetItem = AssistantDevices["targets"][number];

export interface AssistantDevicesDeps {
  fetchAllowed: () => Promise<{ targets: AssistantTargetItem[] } | null>;
  setAllowed: (target: InactiveTarget, allowed: boolean) => Promise<InactiveOutcome>;
  setMultiChannel?: (target: number, multiChannel: boolean) => Promise<InactiveOutcome>;
  setChannelMode?: (target: number, mode: AssistantChannelMode) => Promise<InactiveOutcome>;
}

export interface AssistantDevicesPanel {
  /** The active devices, from each discovery snapshot. */
  setDevices: (devices: Record<string, DeviceInfo>) => void;
  refresh: () => Promise<void>;
}

type RowTuple = [string, InactiveTarget, boolean, boolean | undefined, AssistantChannelMode | undefined];

/** The "Devices for AI assistants" panel of the Advanced view: a box for each device that an assistant may control. */
export function renderAssistantDevices(container: HTMLElement, deps: AssistantDevicesDeps): AssistantDevicesPanel {
  const saveMulti = deps.setMultiChannel ?? setAssistantMultiChannel;
  const saveMode = deps.setChannelMode ?? setAssistantChannelMode;
  let devices: Record<string, DeviceInfo> = {};
  let targets: AssistantTargetItem[] = [];
  const boxes = new Map<InactiveTarget, HTMLInputElement>();
  const multiBoxes = new Map<number, HTMLInputElement>();
  const modeSelects = new Map<number, HTMLSelectElement>();
  const modeHints = new Map<number, HTMLElement>();
  let busy = false;

  const heading = document.createElement("h2");
  heading.textContent = t("assistant.title");
  const description = document.createElement("p");
  description.className = "wholehome-desc";
  description.textContent = t("assistant.desc");
  const status = document.createElement("p");
  status.className = "status";
  status.setAttribute("role", "status");
  const list = document.createElement("ul");
  list.className = "inactive-list";
  container.replaceChildren(heading, description, list, status);

  function say(text: string, kind: "" | "ok" | "err" = ""): void {
    status.className = kind === "" ? "status" : `status ${kind}`;
    status.textContent = text;
  }

  /** The controls stay in the page, so a refresh doesn't take the focus away. */
  function draw(): void {
    const labels = new Map(labelsOf(devices));
    const rows = targets.map(({ target, allowed, multi_channel, channel_mode }): RowTuple => [
      target === "klima" ? t("inactive.klima") : labels.get(String(target)) ?? `#${String(target)}`,
      target,
      allowed,
      multi_channel,
      channel_mode,
    ]);
    rows.sort((a, b) => a[0].localeCompare(b[0]));
    const same = rows.length === list.children.length
      && rows.every(([label, target, , multi, mode], index) => {
        const box = boxes.get(target);
        const multiBox = typeof target === "number" ? multiBoxes.get(target) : undefined;
        const modeSelect = typeof target === "number" ? modeSelects.get(target) : undefined;
        const wantMode = mode !== undefined;
        const wantMulti = !wantMode && multi !== undefined;
        return box !== undefined
          && wantMode === (modeSelect !== undefined)
          && wantMulti === (multiBox !== undefined)
          && list.children[index]?.contains(box) === true
          && box.closest("label")?.textContent === ` ${label}`;
      });
    if (!same) {
      boxes.clear();
      multiBoxes.clear();
      modeSelects.clear();
      modeHints.clear();
      list.replaceChildren(
        ...rows.map(([label, target, , multi, mode]) => row(label, target, mode !== undefined, multi !== undefined)),
      );
    }
    for (const [, target, allowed, multi, mode] of rows) {
      const box = boxes.get(target);
      if (box !== undefined) box.checked = allowed;
      if (typeof target !== "number") continue;
      if (mode !== undefined) {
        const select = modeSelects.get(target);
        if (select !== undefined) select.value = mode;
        const hint = modeHints.get(target);
        if (hint !== undefined) hint.hidden = mode !== "unknown";
      } else if (multi !== undefined) {
        const multiBox = multiBoxes.get(target);
        if (multiBox !== undefined) multiBox.checked = multi;
      }
    }
  }

  function row(text: string, target: InactiveTarget, hasMode: boolean, hasMulti: boolean): HTMLLIElement {
    const box = document.createElement("input");
    box.type = "checkbox";
    box.addEventListener("change", () => { void change(target, box); });
    boxes.set(target, box);
    const label = document.createElement("label");
    label.append(box, " ", text);
    const item = document.createElement("li");
    item.append(label);
    if (hasMode && typeof target === "number") {
      const modeText = t("assistant.channelsLabel");
      const select = document.createElement("select");
      select.setAttribute("aria-label", `${text} — ${modeText}`);
      for (const [value, key] of [
        ["unknown", "assistant.channelsUnknown"],
        ["one", "assistant.channelsOne"],
        ["two", "assistant.channelsTwo"],
      ] as const) {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = t(key);
        select.append(option);
      }
      select.addEventListener("change", () => { void changeMode(target, select); });
      modeSelects.set(target, select);
      const wrap = document.createElement("label");
      wrap.className = "assistant-channels";
      wrap.append(" · ", modeText, " ", select);
      const hint = document.createElement("span");
      hint.className = "assistant-channels-hint wholehome-desc";
      hint.textContent = t("assistant.channelsUnknownHint");
      hint.hidden = true;
      modeHints.set(target, hint);
      item.append(wrap, " ", hint);
    } else if (hasMulti && typeof target === "number") {
      const multiText = t("assistant.multiChannel");
      const multiBox = document.createElement("input");
      multiBox.type = "checkbox";
      multiBox.setAttribute("aria-label", `${text} — ${multiText}`);
      multiBox.addEventListener("change", () => { void changeMulti(target, multiBox); });
      multiBoxes.set(target, multiBox);
      const multiLabel = document.createElement("label");
      multiLabel.className = "assistant-multi";
      multiLabel.append(" · ", multiBox, " ", multiText);
      item.append(multiLabel);
    }
    return item;
  }

  async function change(target: InactiveTarget, box: HTMLInputElement): Promise<void> {
    const allowed = box.checked;
    if (busy) {
      box.checked = !allowed; // one at a time
      return;
    }
    busy = true;
    say("…");
    const outcome = await deps.setAllowed(target, allowed);
    if (outcome === "ok") {
      targets = targets.map((item) => (item.target === target ? { ...item, allowed } : item));
    }
    busy = false;
    const loaded = await load();
    if (!loaded && outcome !== "ok") box.checked = !allowed;
    if (outcome === "ok") say(t("wholeHome.saved"), "ok");
    else say(outcome === "alarm" ? t("inactive.alarm") : t("wholeHome.saveError"), "err");
  }

  async function changeMulti(target: number, multiBox: HTMLInputElement): Promise<void> {
    const multiChannel = multiBox.checked;
    if (busy) {
      multiBox.checked = !multiChannel;
      return;
    }
    busy = true;
    say("…");
    const outcome = await saveMulti(target, multiChannel);
    if (outcome === "ok") {
      targets = targets.map((item) => (item.target === target ? { ...item, multi_channel: multiChannel } : item));
    }
    busy = false;
    const loaded = await load();
    if (!loaded && outcome !== "ok") multiBox.checked = !multiChannel;
    if (outcome === "ok") say(t("wholeHome.saved"), "ok");
    else say(t("wholeHome.saveError"), "err");
  }

  async function changeMode(target: number, select: HTMLSelectElement): Promise<void> {
    const prev = targets.find((item) => item.target === target)?.channel_mode ?? "unknown";
    const next = select.value as AssistantChannelMode;
    if (busy) {
      select.value = prev;
      return;
    }
    busy = true;
    say("…");
    const outcome = await saveMode(target, next);
    if (outcome === "ok") {
      targets = targets.map((item) => (
        item.target === target ? { ...item, channel_mode: next, multi_channel: next === "two" } : item
      ));
      const hint = modeHints.get(target);
      if (hint !== undefined) hint.hidden = next !== "unknown";
    }
    busy = false;
    const loaded = await load();
    if (!loaded && outcome !== "ok") select.value = prev;
    if (outcome === "ok") say(t("wholeHome.saved"), "ok");
    else say(t("wholeHome.saveError"), "err");
  }

  async function load(): Promise<boolean> {
    const next = await deps.fetchAllowed();
    if (next === null) return false;
    if (!busy) {
      targets = next.targets;
      draw();
    }
    return true;
  }

  return {
    setDevices: (next) => {
      devices = next;
      if (!busy) draw();
    },
    refresh: async () => {
      const failed = t("budget.devices.listError");
      if (!await load()) say(failed, "err");
      else if (status.textContent === failed) say("");
    },
  };
}
