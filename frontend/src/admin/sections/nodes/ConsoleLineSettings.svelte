<script lang="ts">
  import { AdminBadge, AdminButton, AdminTable } from "$components/patterns/admin";
  import { navigateConsoleLink } from "$lib/admin/consoleNavigation";
  import type { ConsoleNodesTranslate } from "$lib/admin/consoleNodesTypes";
  import type { ResourceCatalog, CatalogResource } from "$lib/admin/consoleResources";
  import { catalogNodeLabel } from "$lib/admin/nodeLabels";
  import { serviceDate } from "$lib/webapp/independentServices";

  let {
    catalog,
    resource,
    at,
    loading,
    openSettings,
    onrefresh,
    nodeHref,
  }: {
    catalog: ResourceCatalog;
    resource: CatalogResource;
    at: ConsoleNodesTranslate;
    loading: boolean;
    openSettings: boolean;
    onrefresh: () => Promise<void>;
    nodeHref: (id: string) => string;
  } = $props();

  let expanded = $state(false);
  const line = $derived(
    catalog.line_settings?.host_id === resource.id ? catalog.line_settings : null
  );
  const profile = $derived(catalog.profiles.find((p) => p.id === resource.profile_id));
  const fields = ["network", "security", "sni", "alpn", "fingerprint"] as const;
  const networks: Record<string, string> = {
    tcp: "TCP",
    raw: "RAW · TCP",
    ws: "WebSocket · TCP",
    grpc: "gRPC · TCP",
    httpupgrade: "HTTPUpgrade · TCP",
    xhttp: "XHTTP",
    kcp: "mKCP · UDP",
    hysteria: "Hysteria2 · UDP",
  };
  function display(field: (typeof fields)[number], value: string) {
    if (field === "network") return networks[value] ?? at("console_unknown");
    if (field === "security")
      return value === "none" ? at("line_security_none") : value.toUpperCase();
    return value;
  }
  const untilExpiry = $derived(
    line?.certificate_expires_at
      ? Date.parse(line.certificate_expires_at) - Date.parse(catalog.observed_at)
      : null
  );
</script>

<details
  class="line-settings"
  open={openSettings}
  ontoggle={(event) => {
    expanded = event.currentTarget.open;
    if (!expanded) return;
    if (openSettings) {
      const summary = event.currentTarget.querySelector("summary");
      summary?.focus({ preventScroll: true });
      summary?.scrollIntoView({ block: "nearest" });
    }
    void onrefresh();
  }}
>
  <summary
    >{at("line_settings")}
    <AdminBadge wrap>{at("line_readonly")}</AdminBadge>
    {#if !expanded}<span>{at("line_settings_hint")}</span>{/if}
  </summary>
  {#if expanded}
    <div class="settings-body" aria-busy={loading}>
      <div class="settings-heading">
        <span>{at("line_base_hint")}</span>
        <AdminButton size="sm" disabled={loading} onclick={onrefresh}>{at("refresh")}</AdminButton>
      </div>
      {#if loading}
        <p role="status">{at("loading")}</p>
      {:else if !line}
        <p role="status">
          {at(!catalog.observed_panel_version ? "line_version_unknown" : "line_unavailable")}
        </p>
      {:else}
        {#if line.sni.ignored_value}
          <p class="priority" role="status">
            <strong>{at(`line_source_${line.sni.source}`)}</strong>
            {at("line_sni_priority")}
          </p>
        {/if}
        <p class="observation">
          {at("console_resource_observed_version")} · {catalog.observed_panel_version}
          <br />{at("console_resource_observed_at")} · {serviceDate(catalog.observed_at)} · {at(
            "pub_timezone"
          )}
        </p>
        <AdminTable layout="fixed" minWidth="0">
          <thead>
            <tr>
              <th scope="col">{at("console_resource_field")}</th>
              <th scope="col">{at("line_resolved")}</th>
              <th scope="col">{at("account_ops_source")}</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td data-label={at("console_resource_field")}>{at("line_protocol")}</td>
              <td data-label={at("line_resolved")}>{line.protocol.toUpperCase()}</td>
              <td data-label={at("account_ops_source")}>{at("line_source_inbound")}</td>
            </tr>
            {#each fields as field}
              {@const setting = line[field]}
              <tr data-setting={field}>
                <td data-label={at("console_resource_field")}>{at(`line_field_${field}`)}</td>
                <td data-label={at("line_resolved")}>
                  <div class="value">
                    {#if setting.dynamic}
                      {at("line_dynamic")}
                    {:else if setting.value}
                      {display(field, setting.value)}
                    {:else if setting.source === "blank" || setting.source === "panel"}
                      {at("line_blank")}
                    {:else if setting.source === "unknown"}
                      {at("console_unknown")}
                    {:else}—{/if}
                    {#if setting.inbound_value && setting.inbound_value !== setting.value}
                      <small
                        >{at("line_inherited_value", {
                          value: display(field, setting.inbound_value),
                        })}</small
                      >
                    {/if}
                    {#if setting.ignored_value}
                      <small class="ignored"
                        >{at("line_ignored", { value: setting.ignored_value })}</small
                      >
                    {/if}
                  </div>
                </td>
                <td data-label={at("account_ops_source")}>
                  {#if setting.ignored_value || setting.source === "unknown"}
                    <AdminBadge variant="warning" wrap
                      >{at(`line_source_${setting.source}`)}</AdminBadge
                    >
                  {:else}
                    {at(`line_source_${setting.source}`)}
                  {/if}
                </td>
              </tr>
            {/each}
          </tbody>
        </AdminTable>
        {#if line.security.value === "tls"}
          <div class="value" data-line-certificate>
            <strong
              >{at("protocol_expiry")} · {line.certificate_expires_at
                ? serviceDate(line.certificate_expires_at)
                : at("console_unknown")}</strong
            >
            {#if line.certificate_confirmed_at}
              <small
                >{at("line_registration", {
                  date: serviceDate(line.certificate_confirmed_at),
                })}</small
              >
              {#if untilExpiry !== null && untilExpiry <= 48 * 3600 * 1000}
                <AdminBadge wrap variant="warning"
                  >{at(untilExpiry <= 0 ? "line_expired" : "line_due")}</AdminBadge
                >
              {/if}
            {:else}
              <small>{at("line_no_registration")}</small>
            {/if}
          </div>
        {/if}
        {#if profile}
          <div class="value">
            <strong>{at("line_profile", { name: profile.name })}</strong>
            <small>{at("line_profile_hint")}</small>
            {#each profile.node_ids as id (id)}
              {@const node = catalog.nodes.find((item) => item.id === id)}
              {#if node}<a href={nodeHref(id)} onclick={navigateConsoleLink}
                  >{catalogNodeLabel(catalog, node).title}</a
                >
              {:else}<span>{at("console_unknown")}</span>{/if}
            {:else}<span>{at("console_resource_none")}</span>{/each}
          </div>
        {/if}
      {/if}
    </div>
  {/if}
</details>

<style>
  .line-settings {
    min-width: 0;
    overflow-wrap: anywhere;
    border-block: 1px solid var(--admin-border);
  }
  summary {
    scroll-margin-block-start: 12px;
    padding-block: 14px;
    cursor: pointer;
    font-weight: 600;
  }
  summary :global(.admin-badge) {
    margin-inline-start: 6px;
  }
  summary span {
    display: inline-block;
    margin-inline-start: 10px;
    color: var(--admin-muted);
    font-size: 13px;
    font-weight: 400;
  }
  .priority {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 12px;
    background: var(--warning-soft);
    color: var(--warning-text);
    border-inline-start: 3px solid currentColor;
    padding: 10px 14px;
    font-size: 14px;
    line-height: 1.5;
  }
  .settings-body,
  .value {
    display: grid;
    gap: 6px;
    min-width: 0;
  }
  .settings-body {
    gap: 14px;
    padding-bottom: 16px;
  }
  .settings-heading {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .settings-heading,
  .observation,
  small {
    font-size: 13px;
    line-height: 1.5;
    color: var(--admin-muted);
  }
  .value :global(.admin-badge) {
    justify-self: start;
  }
  .ignored {
    color: var(--warning-text);
  }
  p {
    margin: 0;
  }
  td {
    overflow-wrap: anywhere;
  }
  a {
    color: var(--accent-readable);
  }
</style>
