"""Redacted subscription observations. No links, access keys or raw response fields."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from bot.app.web.admin_console_resource_schemas import ConsoleResourceCatalogOut
from bot.app.web.http_contracts import HttpResponseModel


class SubscriptionLinesOut(HttpResponseModel):
    availability: Literal[
        "available", "restricted", "unavailable", "unsupported", "conflict", "not_checked", "denied"
    ] = "not_checked"
    observed_at: datetime | None = None
    total: int | None = None
    matched_host_ids: list[str] = Field(default_factory=list)
    renamed_host_ids: list[str] = Field(default_factory=list)
    unclassified: int | None = None
    duplicates: int | None = None


class PublicationOperationOut(HttpResponseModel):
    id: str
    order_id: str | None
    phase: str
    status: str
    observed_at: datetime


class ConsoleServicePublicationOut(HttpResponseModel):
    service_id: str
    service_revision: int
    status: str
    resource_type: Literal["shared", "dedicated"]
    plan_id: str
    plan_name: str | None
    plan_revision: int | None
    purchase_revision: int
    plan_group_ids: list[str] | None
    configured_group_ids: list[str]
    observed_group_ids: list[str] | None = None
    identity: Literal["confirmed", "conflict", "missing", "unavailable", "not_prepared", "revoked"]
    remote_status: Literal["ACTIVE", "DISABLED", "EXPIRED", "LIMITED"] | None = None
    terms_match: bool | None = None
    sync_pending: bool
    sync_error: str | None
    sync_confirmed_at: datetime | None
    last_usage_sync_at: datetime | None
    used_bytes: int
    quota_bytes: int
    expires_at: datetime
    observed_at: datetime
    catalog: ConsoleResourceCatalogOut
    subscription: SubscriptionLinesOut
    subscription_generated: bool | None = None
    request_history: Literal["observed", "denied", "unknown"] = "unknown"
    last_request_at: datetime | None = Field(
        default=None, description="面板对该身份记录的最近订阅请求，不能证明来源或成功导入。"
    )
    operation: PublicationOperationOut | None = None
    data_plane_verified: Literal[False] = False
