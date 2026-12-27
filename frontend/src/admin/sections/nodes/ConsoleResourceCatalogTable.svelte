<script lang="ts">
  import type { Snippet } from "svelte";
  import LineFlags from "./LineFlags.svelte";
  import { lineInboundLabel } from "$lib/admin/nodeLabels";
  import type { GroupPlans } from "$lib/admin/groupPlans";
  import GroupPlanSummary from "./GroupPlanSummary.svelte";
  import { AdminEntityLink, AdminTable } from "$components/patterns/admin";
  import GroupActions from "./GroupActions.svelte";
  import { resourceRelations } from "$lib/admin/resourceRelations";
  import type { CatalogResource, ResourceKind, ResourceCatalog } from "$lib/admin/consoleResources";
  import type { ConsoleNodesTranslate } from "$lib/admin/consoleNodesTypes";
  let {
    plans = "loading",
    currentUrl = "",
    routePrefix = "",
    catalog,
    rows,
    kind,
    at,
    onOpen,
    lineSettings,
    onEditGroup,
  }: {
    plans?: GroupPlans;
    currentUrl?: string;
    routePrefix?: string;
    catalog: ResourceCatalog;
    rows: CatalogResource[];
    kind: ResourceKind;
    at: ConsoleNodesTranslate;
    onEditGroup?: (id: string, remove?: boolean) => void;
    lineSettings?: Snippet<[string, string]>;
    onOpen: (id: string) => void;
  } = $props();
  const inboundHeader = $derived(
    at(kind === "host" ? "console_rel_inbounds" : "console_nodes_inbounds")
  );
</script>

<div class="catalog-table">
  <AdminTable layout="fixed" aria-label={at("console_catalog_title")}>
    <thead
      ><tr>
        <th>{at("console_resource_name")}</th><th>{inboundHeader}</th>
        {#if kind === "host"}<th>{at("console_catalog_endpoint")}</th><th
            >{at("console_catalog_host_flags")}</th
          >{#if lineSettings}<th>{at("actions")}</th>{/if}{:else if onEditGroup}<th
            >{at("actions")}</th
          >{/if}
      </tr></thead
    >
    <tbody
      >{#each rows as row (row.id)}<tr>
          <td data-label={at("console_resource_name")} data-resource-id={row.id}>
            <AdminEntityLink
              kind="code"
              label={row.name}
              title={at("console_catalog_detail")}
              onclick={() => onOpen(row.id)}
            />
            {#if kind === "group" && currentUrl}<GroupPlanSummary
                {currentUrl}
                {routePrefix}
                {plans}
                id={row.id}
                {at}
              />{/if}
            {#if kind === "group"}<p>
                {at("publish_total")} · {resourceRelations(catalog, row).published?.length ??
                  at("console_unknown")}
              </p>{/if}
          </td>
          <td data-label={inboundHeader}>
            {#if kind === "host"}
              {#each row.inbound_ids as id}
                <div title={id}>
                  {lineInboundLabel(catalog, row.profile_id, id) ?? at("console_unknown")}
                </div>
              {:else}{at("console_resource_none")}{/each}
            {:else}
              {row.inbound_ids.join(", ") || at("console_resource_none")}
            {/if}
          </td>
          {#if kind === "host"}
            <td data-label={at("console_catalog_endpoint")}
              >{row.address ?? at("console_unknown")}<br />{at("console_catalog_port")}: {row.port ??
                at("console_unknown")}</td
            >
            <td data-label={at("console_catalog_host_flags")}><LineFlags resource={row} {at} /></td>
            {#if lineSettings}<td data-label={at("actions")}
                >{@render lineSettings(row.id, row.name)}</td
              >{/if}
          {:else if onEditGroup}<td data-label={at("actions")}
              ><GroupActions id={row.id} {at} {onEditGroup} /></td
            >{/if}
        </tr>{/each}</tbody
    >
  </AdminTable>
</div>

<style>
  .catalog-table {
    min-width: 0;
  }
  td {
    overflow-wrap: anywhere;
  }
  .catalog-table :global(.admin-entity-link-label),
  .catalog-table :global(.admin-entity-link-id) {
    white-space: normal;
    overflow: visible;
    overflow-wrap: anywhere;
  }
</style>
