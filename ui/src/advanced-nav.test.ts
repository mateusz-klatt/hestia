import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { mountAdvancedNav } from "./advanced-nav";
import { loadLocale } from "./i18n";

describe("mountAdvancedNav", () => {
  let adminView: HTMLElement;
  let nav: HTMLElement;

  beforeEach(async () => {
    await loadLocale("en");
    adminView = document.createElement("section");
    adminView.id = "admin-view";
    nav = document.createElement("nav");
    nav.id = "admin-sections";
    nav.hidden = true;
    adminView.appendChild(nav);
    document.body.replaceChildren(adminView);
  });

  afterEach(() => {
    document.body.replaceChildren();
  });

  const links = (): { href: string | null; text: string }[] =>
    [...nav.querySelectorAll("a")].map((a) => ({ href: a.getAttribute("href"), text: a.textContent }));

  it("links to visible Advanced sections including automations and updates when sections appear or hide (#750)", async () => {
    const devices = document.createElement("div");
    devices.id = "admin-devices";

    const inactive = document.createElement("section");
    inactive.id = "inactive";
    const inactiveTitle = document.createElement("h2");
    inactiveTitle.textContent = "Inactive devices";
    inactive.appendChild(inactiveTitle);

    const users = document.createElement("div");
    users.id = "users"; // empty when the user cannot manage accounts

    const mcp = document.createElement("section");
    mcp.id = "mcp-admin";
    mcp.hidden = true;
    const mcpTitle = document.createElement("h2");
    mcpTitle.textContent = "AI connectors";
    const mcpSub = document.createElement("h3");
    mcpSub.textContent = "Subheading ignored";
    mcp.append(mcpTitle, mcpSub);

    const autoHdr = document.createElement("h2");
    autoHdr.id = "auto-hdr";
    autoHdr.textContent = "automations";

    adminView.append(devices, inactive, users, mcp, autoHdr);

    const handle = mountAdvancedNav(adminView, nav);
    expect(nav.hidden).toBe(false);
    expect(nav.getAttribute("aria-label")).toBe("🔧 Advanced");
    expect(links()).toEqual([
      { href: "#admin-devices", text: "Devices" },
      { href: "#inactive", text: "Inactive devices" },
      { href: "#auto-hdr", text: "automations" },
    ]);

    // Unhiding #mcp-admin dynamically adds its top-level heading without picking up inner subheadings.
    mcp.hidden = false;
    await Promise.resolve();
    expect(links()).toEqual([
      { href: "#admin-devices", text: "Devices" },
      { href: "#inactive", text: "Inactive devices" },
      { href: "#mcp-admin", text: "AI connectors" },
      { href: "#auto-hdr", text: "automations" },
    ]);

    handle.dispose();
  });

  it("omits the Devices jump link without ioc.view and stays hidden when fewer than two sections are visible", () => {
    const devices = document.createElement("div");
    devices.id = "admin-devices";
    const users = document.createElement("div");
    users.id = "users";
    const usersTitle = document.createElement("h3");
    usersTitle.textContent = "Users";
    users.appendChild(usersTitle);
    adminView.append(devices, users);

    const handle = mountAdvancedNav(adminView, nav, { showDevices: false });
    expect(nav.hidden).toBe(true);
    expect(links()).toEqual([]);

    const mcp = document.createElement("section");
    mcp.id = "mcp-admin";
    const mcpTitle = document.createElement("h2");
    mcpTitle.textContent = "AI connectors";
    mcp.appendChild(mcpTitle);
    adminView.appendChild(mcp);
    handle.sync();

    expect(nav.hidden).toBe(false);
    expect(links()).toEqual([
      { href: "#users", text: "Users" },
      { href: "#mcp-admin", text: "AI connectors" },
    ]);
    handle.dispose();
  });

  it("keeps #admin-sections.view-switch display:none in style.css when hidden is true", async () => {
    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/style.css", "utf8");
    const styleEl = document.createElement("style");
    styleEl.textContent = `[hidden] { display: none; }\n${css.slice(css.indexOf(".view-switch"), css.indexOf(".room-grid"))}`;
    document.head.append(styleEl);
    nav.className = "view-switch";
    try {
      nav.hidden = true;
      expect(getComputedStyle(nav).display).toBe("none");
      nav.hidden = false;
      expect(getComputedStyle(nav).display).toBe("flex");
    } finally {
      styleEl.remove();
    }
  });
});
