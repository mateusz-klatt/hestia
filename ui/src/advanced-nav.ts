import { t } from "./i18n";

const SECTION_IDS = [
  "inactive",
  "assistant-devices",
  "dbstats",
  "rf433",
  "users",
  "mcp-admin",
  "auto-hdr",
] as const;

export interface AdvancedNavOptions {
  /** Whether the top device table is visible for this session (`ioc.view`). Defaults to true. */
  showDevices?: boolean;
}

export interface AdvancedNavHandle {
  sync: () => void;
  dispose: () => void;
}

function isHiddenWithin(node: Element, boundary: HTMLElement): boolean {
  let cur: Element | null = node;
  while (cur !== null && cur !== boundary) {
    if (cur instanceof HTMLElement && cur.hidden) return true;
    cur = cur.parentElement;
  }
  return false;
}

function sectionTitle(target: HTMLElement): string | null {
  if (target.tagName === "H2" || target.tagName === "H3") {
    const text = target.textContent.trim();
    return text === "" ? null : text;
  }
  const heading = target.querySelector("h2, h3");
  if (heading === null || isHiddenWithin(heading, target)) return null;
  const text = heading.textContent.trim();
  return text === "" ? null : text;
}

/**
 * Renders section jump links at the top of the Advanced view (#750) so Automations and other
 * panels far down the page are reachable in one click without scrolling past the device table.
 */
export function mountAdvancedNav(
  adminView: HTMLElement,
  nav: HTMLElement,
  options: AdvancedNavOptions = {},
): AdvancedNavHandle {
  const showDevices = options.showDevices ?? true;
  let lastSignature = "";

  const collect = (): { id: string; label: string }[] => {
    const items: { id: string; label: string }[] = [];
    if (showDevices) {
      const devices = adminView.querySelector<HTMLElement>("#admin-devices");
      if (devices !== null && !isHiddenWithin(devices, adminView)) {
        items.push({ id: "admin-devices", label: t("budget.devices.title") });
      }
    }
    for (const id of SECTION_IDS) {
      const target = adminView.querySelector<HTMLElement>(`#${id}`);
      if (target === null || isHiddenWithin(target, adminView)) continue;
      const label = sectionTitle(target);
      if (label !== null) items.push({ id, label });
    }
    return items;
  };

  const sync = (): void => {
    const label = t("view.advanced");
    if (nav.getAttribute("aria-label") !== label) {
      nav.setAttribute("aria-label", label);
    }
    const items = collect();
    const shown = items.length >= 2 ? items : [];
    const signature = JSON.stringify(shown);
    if (signature === lastSignature) return;
    lastSignature = signature;
    nav.hidden = shown.length === 0;
    nav.replaceChildren(
      ...shown.map(({ id, label: text }) => {
        const link = document.createElement("a");
        link.className = "view-tab";
        link.style.textDecoration = "none";
        link.href = `#${id}`;
        link.textContent = text;
        return link;
      }),
    );
  };

  sync();
  const observer = new MutationObserver((records) => {
    if (records.every((record) => nav.contains(record.target))) return;
    sync();
  });
  observer.observe(adminView, {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
    attributeFilter: ["hidden"],
  });

  return {
    sync,
    dispose: () => { observer.disconnect(); },
  };
}
