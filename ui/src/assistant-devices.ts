import type { AssistantDevices, DeviceInfo } from "./api/types";
import { t } from "./i18n";
import { labelsOf, type InactiveOutcome, type InactiveTarget } from "./inactive";

export interface AssistantDevicesDeps {
  fetchAllowed: () => Promise<AssistantDevices | null>;
  setAllowed: (target: InactiveTarget, allowed: boolean) => Promise<InactiveOutcome>;
}

export interface AssistantDevicesPanel {
  /** The active devices, from each discovery snapshot. */
  setDevices: (devices: Record<string, DeviceInfo>) => void;
  refresh: () => Promise<void>;
}

/** The "Devices for AI assistants" panel of the Advanced view: a box for each device that an assistant may control. */
export function renderAssistantDevices(container: HTMLElement, deps: AssistantDevicesDeps): AssistantDevicesPanel {
  let devices: Record<string, DeviceInfo> = {};
  let targets: AssistantDevices["targets"] = [];
  const boxes = new Map<InactiveTarget, HTMLInputElement>();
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

  /** The boxes stay in the page, so a refresh doesn't take the focus away. */
  function draw(): void {
    const labels = new Map(labelsOf(devices));
    const rows = targets.map(({ target, allowed }): [string, InactiveTarget, boolean] =>
      [target === "klima" ? t("inactive.klima") : labels.get(String(target)) ?? `#${String(target)}`, target, allowed]);
    rows.sort((a, b) => a[0].localeCompare(b[0]));
    const same = rows.length === list.children.length
      && rows.every(([label, target], index) => {
        const box = boxes.get(target);
        return box !== undefined && list.children[index]?.contains(box) === true
          && box.closest("label")?.textContent === ` ${label}`;
      });
    if (!same) {
      boxes.clear();
      list.replaceChildren(...rows.map(([label, target]) => row(label, target)));
    }
    for (const [, target, allowed] of rows) {
      const box = boxes.get(target);
      if (box !== undefined) box.checked = allowed;
    }
  }

  function row(text: string, target: InactiveTarget): HTMLLIElement {
    const box = document.createElement("input");
    box.type = "checkbox";
    box.addEventListener("change", () => { void change(target, box); });
    boxes.set(target, box);
    const label = document.createElement("label");
    label.append(box, " ", text);
    const item = document.createElement("li");
    item.append(label);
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
      targets = targets.map((item) => (item.target === target ? { target, allowed } : item));
    }
    busy = false;
    const loaded = await load();
    if (!loaded && outcome !== "ok") box.checked = !allowed;
    if (outcome === "ok") say(t("wholeHome.saved"), "ok");
    else say(outcome === "alarm" ? t("inactive.alarm") : t("wholeHome.saveError"), "err");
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
