<script lang="ts">
  import { AdminBadge } from "$components/patterns/admin";
  import type { ConsoleNodesTranslate } from "$lib/admin/consoleNodesTypes";
  import type { CatalogResource } from "$lib/admin/consoleResources";

  let { resource, at }: { resource: CatalogResource; at: ConsoleNodesTranslate } = $props();
</script>

<div class="resource-flags">
  <AdminBadge wrap variant={resource.is_disabled === true ? "warning" : "muted"}>
    {at(
      resource.is_disabled === null
        ? "console_rel_state_unknown"
        : resource.is_disabled
          ? "console_rel_disabled"
          : "console_rel_enabled"
    )}
  </AdminBadge>
  <AdminBadge wrap variant={resource.is_hidden === true ? "warning" : "muted"}>
    {at(
      resource.is_hidden === null
        ? "console_rel_visibility_unknown"
        : resource.is_hidden
          ? "console_rel_hidden"
          : "console_rel_visible"
    )}
  </AdminBadge>
</div>

<style>
  .resource-flags {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    min-width: 0;
  }
</style>
