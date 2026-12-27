import { expect, test } from "@playwright/test";
import { capture, installResources, labels, query } from "./fixtures/resource-operations";

for (const width of [1440, 390]) {
  test(`line shortcuts open only the requested settings and restore focus at ${width}`, async ({
    page,
  }, info) => {
    await page.setViewportSize({ width, height: 880 });
    const fixture = await installResources(page, "zh-hans");
    const { catalog, trace } = fixture;
    const [host] = catalog.hosts;
    const reads = () => trace.calls.filter((call) => call.path.includes("line_settings_for="));
    await page.goto(`/demo/runtime/admin/node-resources${query}&resources_kind=host`);
    const root = page.locator(".console-resources");
    const shortcut = root.locator(`[data-line-settings-for="${host.id}"]`);
    const dialog = page.getByRole("dialog");
    for (const view of ["cards", "table"]) {
      if (view === "table")
        await root
          .getByRole("button", { name: labels("zh-hans")("console_nodes_view_table") })
          .click();
      await expect(shortcut).toBeVisible();
      await expect(shortcut).toHaveAccessibleName(
        `${labels("zh-hans")("line_settings")} · ${host.name}`
      );
      await expect(root).toContainText("VLESS");
      await capture(page, root, info, view);
      const before = view === "cards" ? 0 : 1;
      expect(reads()).toHaveLength(before);
      await shortcut.press("Enter");
      await expect(dialog.locator(".line-settings[open] [data-setting=sni]")).toContainText(
        "edge.example.test"
      );
      await expect(dialog.locator(".line-settings summary")).toBeFocused();
      await expect(dialog.getByRole("heading", { name: host.name, exact: true })).toBeInViewport();
      expect(reads()).toHaveLength(before + 1);
      expect(reads().at(-1)?.path).toContain(host.id);
      await page.keyboard.press("Escape");
      await expect(dialog).toHaveCount(0);
      await expect(shortcut).toBeFocused();
    }
    await root.locator("[data-resource-id] button").first().click();
    await expect(dialog.locator(".line-settings summary")).toBeVisible();
    await expect(dialog.locator(".line-settings[open]")).toHaveCount(0);
    expect(reads()).toHaveLength(2);
    expect(fixture.writes()).toHaveLength(0);
    fixture.finish();
  });

  for (const language of ["zh-hans", "en", "ru"] as const) {
    test(`advanced line settings · ${language} · ${width}`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: 950 });
      const label = labels(language);
      const fixture = await installResources(page, language);
      const { catalog, trace } = fixture;
      const [host] = catalog.hosts;
      const other = {
        ...host,
        id: "50000000-0000-0000-0000-000000000099",
        name: "Shared line",
        address: "relay.example.test",
      };
      catalog.hosts.push(other);
      const reads = () => trace.calls.filter((call) => call.path.includes("line_settings_for="));
      await page.goto(
        `/demo/runtime/admin/node-resources${query}&resources_kind=host&resource_id=${host.id}`
      );
      const detail = page.getByRole("dialog", {
        name: label("console_catalog_detail"),
        exact: true,
      });
      const section = detail.locator(".line-settings");
      const summary = section.locator("summary");
      const reload = section.getByRole("button", { name: label("refresh"), exact: true });
      await expect(summary).toContainText(label("line_settings"));
      await expect(reload).toBeHidden();
      expect(reads()).toHaveLength(0);
      await summary.focus();
      await summary.press("Enter");
      const sni = section.locator("[data-setting=sni]");
      await expect(sni).toContainText("edge.example.test");
      await expect(sni).toContainText(label("line_source_inbound"));
      await expect(section.locator("[data-setting=alpn]")).toContainText(
        label("line_source_not_applicable")
      );
      await expect(section.locator("[data-setting=fingerprint]")).toContainText(
        label("line_source_panel")
      );
      await expect(section.locator("[data-line-certificate]")).toHaveCount(0);
      await expect(section.locator("a")).toContainText(catalog.nodes[0].name);
      await expect(section.locator("input,select,textarea")).toHaveCount(0);
      expect(reads()).toHaveLength(1);
      expect(reads()[0].path).toContain(host.id);
      await detail.getByRole("link", { name: other.name, exact: true }).click();
      await expect(reload).toBeHidden();
      await summary.click();
      await expect(sni).toContainText(other.address);
      await expect(section.getByRole("status")).toContainText(label("line_sni_priority"));
      await expect(sni).toContainText(label("line_ignored").replace("{value}", "alt.example.test"));
      await expect(sni).toContainText(
        label("line_inherited_value").replace("{value}", "edge.example.test")
      );
      expect(reads().at(-1)?.path).toContain(other.id);
      await sni.evaluate((row) => row.scrollIntoView({ block: "center" }));
      await expect(sni).toBeInViewport({ ratio: 1 });
      await detail.screenshot({
        path: info.outputPath("sni-priority.png"),
        animations: "disabled",
      });
      const relationships = detail.locator('[data-links-for="host"]');
      await relationships.click();
      const linked = page.getByRole("dialog", { name: label("links_title"), exact: true });
      await expect(linked).toContainText(other.name);
      await page.keyboard.press("Escape");
      await expect(linked).toBeHidden();
      await expect(relationships).toBeFocused();
      await expect(sni).toContainText(other.address);
      const base = { dynamic: false, ignored_value: null, inbound_value: null };
      const longName = "s".repeat(62) + ".example.test";
      catalog.profiles[0].inbounds[0].protocol = "hy2";
      catalog.profiles[0].inbounds[0].tag = "hy2-main";
      catalog.line_settings = {
        host_id: other.id,
        protocol: "hy2",
        network: { ...base, source: "inbound", value: "hysteria" },
        security: { ...base, source: "inbound", value: "tls" },
        sni: { ...base, source: "host", value: longName, inbound_value: "old.example.test" },
        alpn: { ...base, source: "host", value: "h3" },
        fingerprint: { ...base, source: "unknown", value: null },
        certificate_expires_at: "2026-10-24T10:00:00Z",
        certificate_confirmed_at: "2026-10-23T23:00:00Z",
      };
      catalog.observed_at = "2026-10-24T08:00:00Z";
      await reload.click();
      await expect(sni).toContainText(longName);
      await expect(section).toContainText("Hysteria2 · UDP");
      await expect(detail.locator(".resource-relations")).toContainText("HY2");
      await expect(section).toContainText(label("line_due"));
      await expect(section).toContainText("2026-10-24 18:00");
      await expect(section).toContainText("2026-10-24 07:00");
      await expect(section).not.toContainText("alt.example.test");
      await expect(section).not.toContainText(label("line_sni_priority"));
      await expect(section.locator("[data-setting=fingerprint]")).toContainText(
        label("line_source_unknown")
      );
      await sni.scrollIntoViewIfNeeded();
      await capture(page, detail, info, "tls-registration");
      expect(
        await section.locator(".admin-table-wrap").evaluate((el) => el.scrollWidth - el.clientWidth)
      ).toBeLessThanOrEqual(2);
      catalog.line_settings = null;
      catalog.observed_panel_version = null;
      await reload.click();
      await expect(section).toContainText(label("line_version_unknown"));
      await expect(sni).toHaveCount(0);
      await expect(section).not.toContainText(longName);
      trace.fail = "settings";
      await reload.click();
      await expect(detail).toHaveCount(0);
      await expect(page.getByRole("alert")).toContainText(label("console_catalog_load_failed"));
      await expect(page.locator("body")).not.toContainText("private_upstream_credential");
      expect(reads().every((call) => call.method === "GET")).toBe(true);
      expect(fixture.writes()).toHaveLength(0);
      fixture.finish();
    });
  }
}
