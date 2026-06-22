"""
Yandex Direct MCP Server (v0.2)
================================
Local stdio MCP server exposing Yandex Direct API v5 as tools for Claude.

Covers the full campaign management lifecycle:
  READ   — list/inspect campaigns, groups, ads, keywords, balance, reports
  CREATE — add campaigns, ad groups, ads, keywords, negative keywords
  UPDATE — update campaigns, ads, keywords
  DELETE — delete ads, keywords, archive campaigns
  ACTIONS — suspend/resume campaigns, moderate ads, set bids

Design rules (do not remove):
  - Sandbox by default. YDIRECT_ENV=production to hit live data.
  - All mutating tools require confirm=True to execute. confirm=False returns
    the exact payload that *would* be sent — no side effects. See suspend_campaigns.
  - Bids and budgets are always in MICROS in the API: 1 RUB = 1_000_000 micros.
    Every tool that touches money reminds Claude of this in its docstring.
  - Direct API returns HTTP 200 even on errors; we normalize them to DirectAPIError.
  - Reports service is async: separate endpoint, polling up to 5 min.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SANDBOX_URL = "https://api-sandbox.direct.yandex.com/json/v5"
PRODUCTION_URL = "https://api.direct.yandex.com/json/v5"

SANDBOX_REPORTS = "https://api-sandbox.direct.yandex.com/v5/reports"
PRODUCTION_REPORTS = "https://api.direct.yandex.com/v5/reports"


@dataclass
class Config:
    token: str
    env: str  # "sandbox" | "production"
    client_login: str | None = None

    @property
    def base_url(self) -> str:
        return SANDBOX_URL if self.env == "sandbox" else PRODUCTION_URL

    @property
    def reports_url(self) -> str:
        return SANDBOX_REPORTS if self.env == "sandbox" else PRODUCTION_REPORTS


def load_config() -> Config:
    token = os.environ.get("YDIRECT_TOKEN")
    if not token:
        raise RuntimeError(
            "YDIRECT_TOKEN env var is required. "
            "Get one at https://oauth.yandex.com/ with scope 'direct:api'."
        )
    env = os.environ.get("YDIRECT_ENV", "sandbox").lower()
    if env not in {"sandbox", "production"}:
        raise RuntimeError(f"YDIRECT_ENV must be 'sandbox' or 'production', got {env!r}")
    return Config(
        token=token,
        env=env,
        client_login=os.environ.get("YDIRECT_CLIENT_LOGIN"),
    )


# ---------------------------------------------------------------------------
# Direct API client
# ---------------------------------------------------------------------------


class DirectAPIError(Exception):
    """Raised when Direct API returns an error object in the response body."""

    def __init__(self, code: int, message: str, detail: str = ""):
        self.code = code
        self.message = message
        self.detail = detail
        super().__init__(f"[{code}] {message}" + (f" — {detail}" if detail else ""))


@dataclass
class CallResult:
    """Wraps API result + units consumed (from response headers)."""
    result: dict[str, Any]
    units_used: int = 0
    units_left: int = 0
    units_limit: int = 0


class DirectClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._http = httpx.Client(timeout=60.0)

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Accept-Language": "ru",
            "Content-Type": "application/json; charset=utf-8",
        }
        if self.cfg.client_login:
            h["Client-Login"] = self.cfg.client_login
        return h

    def call(self, service: str, method: str, params: dict[str, Any]) -> CallResult:
        """POST to /{service} with {method, params}. Returns CallResult with result + units."""
        url = f"{self.cfg.base_url}/{service}"
        payload = {"method": method, "params": params}
        resp = self._http.post(url, json=payload, headers=self._headers())
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            err = data["error"]
            raise DirectAPIError(
                code=err.get("error_code", 0),
                message=err.get("error_string", "Unknown error"),
                detail=err.get("error_detail", ""),
            )
        # Parse Units header: "deducted/used/limit" e.g. "10/450/1000"
        units_used = units_left = units_limit = 0
        units_header = resp.headers.get("Units", "")
        if units_header:
            parts = units_header.split("/")
            if len(parts) == 3:
                try:
                    units_used = int(parts[0])
                    units_left = int(parts[1])
                    units_limit = int(parts[2])
                except ValueError:
                    pass
        return CallResult(
            result=data.get("result", {}),
            units_used=units_used,
            units_left=units_left,
            units_limit=units_limit,
        )

    def request_report(
        self,
        report_spec: dict[str, Any],
        wait: bool = True,
        max_wait_s: int = 300,
    ) -> str:
        """Submit a report request and poll until ready. Returns TSV text."""
        headers = {
            "Authorization": f"Bearer {self.cfg.token}",
            "Accept-Language": "ru",
            "processingMode": "auto",
            "returnMoneyInMicros": "false",
            "skipReportHeader": "true",
            "skipReportSummary": "true",
        }
        if self.cfg.client_login:
            headers["Client-Login"] = self.cfg.client_login

        payload = {"params": report_spec}
        deadline = time.time() + max_wait_s

        while True:
            resp = self._http.post(self.cfg.reports_url, json=payload, headers=headers)
            if resp.status_code == 200:
                return resp.text
            if resp.status_code in (201, 202):
                if not wait:
                    return ""
                retry_in = int(resp.headers.get("retryIn", "5"))
                if time.time() + retry_in > deadline:
                    raise DirectAPIError(
                        code=-1,
                        message=f"Report not ready within {max_wait_s}s",
                    )
                time.sleep(retry_in)
                continue
            raise DirectAPIError(
                code=resp.status_code,
                message="Reports service error",
                detail=resp.text[:500],
            )


# ---------------------------------------------------------------------------
# MCP server + helpers
# ---------------------------------------------------------------------------

mcp = FastMCP("yandex-direct")
_cfg = load_config()
_client = DirectClient(_cfg)


def _env_tag() -> str:
    return _cfg.env


def _result_with_units(cr: CallResult, extra: dict[str, Any] | None = None) -> dict:
    """Merge CallResult into a response dict with units metadata."""
    out: dict[str, Any] = {"env": _env_tag()}
    if extra:
        out.update(extra)
    if cr.units_limit:
        out["units"] = {
            "used": cr.units_used,
            "left": cr.units_left,
            "limit": cr.units_limit,
        }
    return out


def _dry_run(service: str, method: str, params: dict, note: str = "") -> dict:
    base = {
        "dry_run": True,
        "env": _env_tag(),
        "would_call": {"service": service, "method": method, "params": params},
        "note": "Pass confirm=True to execute." + (f" {note}" if note else ""),
    }
    return base


# ===========================================================================
# READ TOOLS — safe, no confirmation needed
# ===========================================================================


@mcp.tool()
def list_campaigns(
    limit: int = 50,
    states: list[str] | None = None,
    types: list[str] | None = None,
) -> dict:
    """
    List advertising campaigns on the connected account.

    Args:
        limit: Max campaigns to return (1–10000).
        states: Filter by state — any of: ON, OFF, SUSPENDED, ENDED, ARCHIVED, CONVERTED.
        types: Filter by type — any of: TEXT_CAMPAIGN, MOBILE_APP_CAMPAIGN,
               CPM_BANNER_CAMPAIGN, UNIFIED_CAMPAIGN.

    Returns campaign id, name, type, status, state, daily budget, funds, start date.
    """
    criteria: dict[str, Any] = {}
    if states:
        criteria["States"] = states
    if types:
        criteria["Types"] = types

    cr = _client.call(
        "campaigns",
        "get",
        {
            "SelectionCriteria": criteria,
            "FieldNames": [
                "Id", "Name", "Type", "Status", "State",
                "DailyBudget", "Funds", "StartDate", "EndDate",
                "Statistics",
            ],
            "Page": {"Limit": limit},
        },
    )
    return _result_with_units(cr, {"campaigns": cr.result.get("Campaigns", [])})


@mcp.tool()
def list_ad_groups(campaign_ids: list[int], limit: int = 100) -> dict:
    """
    List ad groups for the given campaign IDs.

    Args:
        campaign_ids: One or more campaign IDs.
        limit: Max results (1–10000).
    """
    cr = _client.call(
        "adgroups",
        "get",
        {
            "SelectionCriteria": {"CampaignIds": campaign_ids},
            "FieldNames": [
                "Id", "Name", "CampaignId", "Status", "Type",
                "RegionIds", "NegativeKeywords",
            ],
            "Page": {"Limit": limit},
        },
    )
    return _result_with_units(cr, {"ad_groups": cr.result.get("AdGroups", [])})


@mcp.tool()
def list_ads(
    ad_group_ids: list[int] | None = None,
    campaign_ids: list[int] | None = None,
    states: list[str] | None = None,
    limit: int = 100,
) -> dict:
    """
    List ads for given ad groups or campaigns.

    Args:
        ad_group_ids: Filter by ad group IDs (preferred for precision).
        campaign_ids: Filter by campaign IDs.
        states: Filter by state — ON, OFF, SUSPENDED, REJECTED, ARCHIVED.
        limit: Max results.

    At least one of ad_group_ids or campaign_ids is required.
    """
    if not ad_group_ids and not campaign_ids:
        raise ValueError("Provide ad_group_ids or campaign_ids")

    criteria: dict[str, Any] = {}
    if ad_group_ids:
        criteria["AdGroupIds"] = ad_group_ids
    if campaign_ids:
        criteria["CampaignIds"] = campaign_ids
    if states:
        criteria["States"] = states

    cr = _client.call(
        "ads",
        "get",
        {
            "SelectionCriteria": criteria,
            "FieldNames": ["Id", "AdGroupId", "CampaignId", "State", "Status", "Type"],
            "TextAdFieldNames": ["Title", "Title2", "Text", "Href", "Mobile",
                                 "SitelinkSetId", "DisplayUrlPath"],
            "Page": {"Limit": limit},
        },
    )
    return _result_with_units(cr, {"ads": cr.result.get("Ads", [])})


@mcp.tool()
def list_keywords(
    ad_group_ids: list[int] | None = None,
    campaign_ids: list[int] | None = None,
    limit: int = 500,
) -> dict:
    """
    List keywords with current bids.

    Args:
        ad_group_ids: Filter by ad group IDs.
        campaign_ids: Filter by campaign IDs.
        limit: Max results (1–10000).

    At least one filter is required.
    Note: Bids returned are in MICROS (1 RUB = 1_000_000).
    """
    if not ad_group_ids and not campaign_ids:
        raise ValueError("Provide ad_group_ids or campaign_ids")

    criteria: dict[str, Any] = {}
    if ad_group_ids:
        criteria["AdGroupIds"] = ad_group_ids
    if campaign_ids:
        criteria["CampaignIds"] = campaign_ids

    cr = _client.call(
        "keywords",
        "get",
        {
            "SelectionCriteria": criteria,
            "FieldNames": [
                "Id", "Keyword", "AdGroupId", "CampaignId",
                "State", "Status", "Bid", "ContextBid",
                "UserParam1", "UserParam2",
            ],
            "Page": {"Limit": limit},
        },
    )
    return _result_with_units(cr, {"keywords": cr.result.get("Keywords", [])})


@mcp.tool()
def get_balance() -> dict:
    """Return current account balance and key financial info."""
    cr = _client.call("clients", "get", {"FieldNames": ["Accounts", "ClientInfo", "Currency"]})
    return _result_with_units(cr, {"clients": cr.result.get("Clients", [])})


@mcp.tool()
def get_report(
    report_type: str,
    date_from: str,
    date_to: str,
    field_names: list[str],
    campaign_ids: list[int] | None = None,
    ad_group_ids: list[int] | None = None,
) -> dict:
    """
    Run a Reports-service query and return rows as list of dicts.

    Args:
        report_type: CAMPAIGN_PERFORMANCE_REPORT | AD_PERFORMANCE_REPORT |
                     KEYWORD_PERFORMANCE_REPORT | SEARCH_QUERY_PERFORMANCE_REPORT |
                     AD_GROUP_PERFORMANCE_REPORT.
        date_from: YYYY-MM-DD (start of period).
        date_to: YYYY-MM-DD (end of period).
        field_names: Columns to include, e.g.
            ["CampaignId","CampaignName","Impressions","Clicks","Cost","Ctr","AvgCpc"].
        campaign_ids: Optional — limit report to these campaigns.
        ad_group_ids: Optional — limit report to these ad groups.

    Notes:
        - Cost is returned in RUB (not micros) — the server requests returnMoneyInMicros=false.
        - Reports API is async; this tool polls up to 5 minutes.
        - Popular field_names: Impressions, Clicks, Cost, Ctr, AvgCpc, Conversions,
          CostPerConversion, BounceRate, AvgPageviews, AvgSessionDuration.
    """
    selection: dict[str, Any] = {"DateFrom": date_from, "DateTo": date_to}
    filters = []
    if campaign_ids:
        filters.append({
            "Field": "CampaignId",
            "Operator": "IN",
            "Values": [str(i) for i in campaign_ids],
        })
    if ad_group_ids:
        filters.append({
            "Field": "AdGroupId",
            "Operator": "IN",
            "Values": [str(i) for i in ad_group_ids],
        })
    if filters:
        selection["Filter"] = filters

    spec: dict[str, Any] = {
        "SelectionCriteria": selection,
        "FieldNames": field_names,
        "ReportName": f"mcp_{int(time.time())}",
        "ReportType": report_type,
        "DateRangeType": "CUSTOM_DATE",
        "Format": "TSV",
        "IncludeVAT": "YES",
    }

    tsv = _client.request_report(spec)
    lines = [ln for ln in tsv.splitlines() if ln.strip()]
    if not lines:
        return {"env": _env_tag(), "rows": [], "warning": "empty report"}
    header = lines[0].split("\t")
    rows = [dict(zip(header, ln.split("\t"))) for ln in lines[1:]]
    return {"env": _env_tag(), "row_count": len(rows), "rows": rows}


# ===========================================================================
# MUTATING TOOLS — all require confirm=True to execute
# ===========================================================================

# ---------------------------------------------------------------------------
# Campaigns — lifecycle
# ---------------------------------------------------------------------------


@mcp.tool()
def add_campaigns(
    campaigns: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Create one or more TEXT_CAMPAIGN campaigns.

    Args:
        campaigns: List of campaign objects. Each must include:
            - Name (str): campaign name (required)
            - StartDate (str): YYYY-MM-DD (required)
            - EndDate (str, optional): YYYY-MM-DD
            - DailyBudget (dict, optional): {"Amount": <micros>, "Mode": "STANDARD"|"DISTRIBUTED"}
            - NegativeKeywords (list[str], optional): minus-words for entire campaign
            - TextCampaign (dict, required for TEXT_CAMPAIGN): bidding strategy config
                - ManualCPC (search only, no networks):
                    {"BiddingStrategy": {
                        "Search": {"BiddingStrategyType": "HIGHEST_POSITION"},
                        "Network": {"BiddingStrategyType": "SERVING_OFF"}
                    }}
                - Auto, max clicks (recommended for new campaigns):
                    {"BiddingStrategy": {
                        "Search": {"BiddingStrategyType": "WB_MAXIMUM_CLICKS",
                                   "WbMaximumClicks": {"WeeklySpendLimit": <micros>}},
                        "Network": {"BiddingStrategyType": "NETWORK_DEFAULT"}
                    }}
                - Auto, target CPC:
                    {"BiddingStrategy": {
                        "Search": {"BiddingStrategyType": "AVERAGE_CPC",
                                   "AverageCpc": {"AverageCpc": <micros>}},
                        "Network": {"BiddingStrategyType": "NETWORK_DEFAULT"}
                    }}

        confirm: True to actually create campaigns; False returns dry-run plan.

    MONEY NOTE: DailyBudget.Amount and all bid values are in MICROS.
                1 RUB = 1_000_000 micros.  300 RUB/day = 300_000_000.
    """
    # Inject Type default if missing
    normalized = []
    for c in campaigns:
        camp = dict(c)
        camp.setdefault("Type", "TEXT_CAMPAIGN")
        normalized.append(camp)

    payload = {"Campaigns": normalized}
    if not confirm:
        return _dry_run("campaigns", "add", payload,
                        "MONEY: DailyBudget and bids in MICROS (1 RUB = 1_000_000).")
    cr = _client.call("campaigns", "add", payload)
    added = cr.result.get("AddResults", [])
    return _result_with_units(cr, {"added": added, "created_count": len(added)})


@mcp.tool()
def update_campaigns(
    campaigns: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Update campaign settings (name, dates, budget, negative keywords, strategy).

    Args:
        campaigns: List of objects with Id (required) + fields to change:
            - Id (int): campaign ID (required)
            - Name (str, optional): new name
            - EndDate (str, optional): YYYY-MM-DD or null to remove
            - DailyBudget (dict, optional): {"Amount": <micros>, "Mode": "STANDARD"|"DISTRIBUTED"}
            - NegativeKeywords (dict, optional): {"Items": ["минус1", "минус2"]}
            - TextCampaign (dict, optional): update bidding strategy (same format as add_campaigns)

        confirm: True to execute; False returns dry-run plan.

    MONEY NOTE: DailyBudget.Amount is in MICROS (1 RUB = 1_000_000).
    """
    payload = {"Campaigns": campaigns}
    if not confirm:
        return _dry_run("campaigns", "update", payload,
                        "MONEY: DailyBudget in MICROS (1 RUB = 1_000_000).")
    cr = _client.call("campaigns", "update", payload)
    return _result_with_units(cr, {"results": cr.result.get("UpdateResults", [])})


@mcp.tool()
def suspend_campaigns(campaign_ids: list[int], confirm: bool = False) -> dict:
    """
    Pause (suspend) one or more campaigns.

    Args:
        campaign_ids: List of campaign IDs to suspend.
        confirm: False (default) shows dry-run plan; True actually suspends.
    """
    payload = {"SelectionCriteria": {"Ids": campaign_ids}}
    if not confirm:
        return _dry_run("campaigns", "suspend", payload)
    cr = _client.call("campaigns", "suspend", payload)
    return _result_with_units(cr, {"result": cr.result})


@mcp.tool()
def resume_campaigns(campaign_ids: list[int], confirm: bool = False) -> dict:
    """
    Resume previously suspended campaigns.

    Args:
        campaign_ids: List of campaign IDs to resume.
        confirm: False (default) shows dry-run plan; True executes.
    """
    payload = {"SelectionCriteria": {"Ids": campaign_ids}}
    if not confirm:
        return _dry_run("campaigns", "resume", payload)
    cr = _client.call("campaigns", "resume", payload)
    return _result_with_units(cr, {"result": cr.result})


@mcp.tool()
def archive_campaigns(campaign_ids: list[int], confirm: bool = False) -> dict:
    """
    Archive campaigns (they become read-only, stats preserved).

    Campaign must be suspended first. Archived campaigns cannot be unarchived via API.

    Args:
        campaign_ids: List of campaign IDs to archive.
        confirm: False (default) shows dry-run plan; True archives.
    """
    payload = {"SelectionCriteria": {"Ids": campaign_ids}}
    if not confirm:
        return _dry_run("campaigns", "archive", payload,
                        "WARNING: archived campaigns cannot be unarchived via API.")
    cr = _client.call("campaigns", "archive", payload)
    return _result_with_units(cr, {"result": cr.result})


# ---------------------------------------------------------------------------
# Ad Groups
# ---------------------------------------------------------------------------


@mcp.tool()
def add_ad_groups(
    ad_groups: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Create ad groups inside existing campaigns.

    Args:
        ad_groups: List of ad group objects. Each must include:
            - Name (str): group name (required)
            - CampaignId (int): parent campaign ID (required)
            - RegionIds (list[int]): geo targeting region IDs (required).
              Russia = 225, Moscow = 1, Saint-Petersburg = 2.
              Use get region IDs from Yandex geo tree.
            - Type (str, optional): "TEXT_AD_GROUP" (default), "MOBILE_APP_AD_GROUP"
            - NegativeKeywords (list[str], optional): minus-words for this group
            - TrackingParams (str, optional): UTM params appended to URLs

        confirm: True to execute; False returns dry-run plan.
    """
    normalized = []
    for ag in ad_groups:
        g = dict(ag)
        g.setdefault("Type", "TEXT_AD_GROUP")
        if "NegativeKeywords" in g and isinstance(g["NegativeKeywords"], list):
            g["NegativeKeywords"] = {"Items": g["NegativeKeywords"]}
        normalized.append(g)

    payload = {"AdGroups": normalized}
    if not confirm:
        return _dry_run("adgroups", "add", payload,
                        "RegionIds: Russia=225, Moscow=1, SPb=2.")
    cr = _client.call("adgroups", "add", payload)
    added = cr.result.get("AddResults", [])
    return _result_with_units(cr, {"added": added, "created_count": len(added)})


# ---------------------------------------------------------------------------
# Ads
# ---------------------------------------------------------------------------


@mcp.tool()
def add_ads(
    ads: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Create text ads in ad groups.

    Args:
        ads: List of ad objects. Each must include:
            - AdGroupId (int): target ad group (required)
            - TextAd (dict): ad content (required for text ads):
                - Title (str): headline, max 35 chars (required)
                - Title2 (str, optional): second headline, max 30 chars
                - Text (str): body text, max 81 chars (required)
                - Href (str, optional): destination URL (can be set at group/keyword level)
                - Mobile (str): "YES"|"NO" — whether this is a mobile-only ad (default "NO")
                - DisplayUrlPath (str, optional): display URL path after domain (max 20 chars)
                - SitelinkSetId (int, optional): ID of sitelink extension set
                - VCardId (int, optional): ID of contact info card

        confirm: True to execute; False returns dry-run plan.

    TIPS:
        - Title + Title2 must fit Yandex requirements (no caps abuse, no prohibited phrases).
        - After creation, ads go to DRAFT status — call moderate_ads to submit for review.
        - Create multiple ads per group (2-3) for A/B testing — Yandex will rotate them.
    """
    payload = {"Ads": ads}
    if not confirm:
        return _dry_run("ads", "add", payload,
                        "After creation call moderate_ads to submit for review.")
    cr = _client.call("ads", "add", payload)
    added = cr.result.get("AddResults", [])
    return _result_with_units(cr, {"added": added, "created_count": len(added)})


@mcp.tool()
def update_ads(
    ads: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Update text ads (title, text, URL, etc.).

    Note: Updating an approved ad resets it to DRAFT — it must be re-moderated.

    Args:
        ads: List of objects with Id + fields to change:
            - Id (int): ad ID (required)
            - TextAd (dict, optional): fields to update:
                - Title (str): new headline (max 35 chars)
                - Title2 (str): new second headline (max 30 chars)
                - Text (str): new body (max 81 chars)
                - Href (str): new destination URL
                - DisplayUrlPath (str): display path after domain (max 20 chars)

        confirm: True to execute; False returns dry-run plan.
    """
    payload = {"Ads": ads}
    if not confirm:
        return _dry_run("ads", "update", payload,
                        "Updated ads return to DRAFT and need re-moderation.")
    cr = _client.call("ads", "update", payload)
    return _result_with_units(cr, {"results": cr.result.get("UpdateResults", [])})


@mcp.tool()
def moderate_ads(ad_ids: list[int], confirm: bool = False) -> dict:
    """
    Submit ads for moderation review by Yandex.

    Ads must be in DRAFT or REJECTED status. Moderation usually takes a few hours.
    After approval the ads get ON status and start serving.

    Args:
        ad_ids: List of ad IDs to submit.
        confirm: True to submit; False returns dry-run plan.
    """
    payload = {"SelectionCriteria": {"Ids": ad_ids}}
    if not confirm:
        return _dry_run("ads", "moderate", payload,
                        "Only DRAFT or REJECTED ads can be submitted.")
    cr = _client.call("ads", "moderate", payload)
    return _result_with_units(cr, {"result": cr.result})


@mcp.tool()
def delete_ads(ad_ids: list[int], confirm: bool = False) -> dict:
    """
    Permanently delete ads.

    WARNING: Deletion is irreversible. Stats for deleted ads are lost.
    Consider archiving campaigns instead if you want to keep history.

    Args:
        ad_ids: List of ad IDs to delete.
        confirm: True to delete; False returns dry-run plan.
    """
    payload = {"SelectionCriteria": {"Ids": ad_ids}}
    if not confirm:
        return _dry_run("ads", "delete", payload,
                        "IRREVERSIBLE. Stats for deleted ads are lost.")
    cr = _client.call("ads", "delete", payload)
    return _result_with_units(cr, {"result": cr.result})


# ---------------------------------------------------------------------------
# Keywords
# ---------------------------------------------------------------------------


@mcp.tool()
def add_keywords(
    keywords: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Add keywords to ad groups.

    Args:
        keywords: List of keyword objects. Each must include:
            - AdGroupId (int): target ad group (required)
            - Keyword (str): keyword phrase, e.g. "купить ноутбук москва" (required).
              Use ! to fix word form: "!купить ноутбук"
              Use + to fix stop words: "ноутбук +в москве"
              Use quotes for exact phrase: '"купить ноутбук"'
              Use [] to fix word order: "[купить ноутбук]"
            - Bid (int, optional): search bid in MICROS. 30 RUB = 30_000_000.
            - ContextBid (int, optional): YAN (network) bid in MICROS.
            - UserParam1 (str, optional): custom parameter 1 (passed in URL)
            - UserParam2 (str, optional): custom parameter 2 (passed in URL)

        confirm: True to add keywords; False returns dry-run plan.

    MONEY NOTE: Bid and ContextBid are in MICROS (1 RUB = 1_000_000).
                Example: 50 RUB bid = 50_000_000.
    """
    payload = {"Keywords": keywords}
    if not confirm:
        return _dry_run("keywords", "add", payload,
                        "MONEY: Bid/ContextBid in MICROS (1 RUB = 1_000_000). 50 RUB = 50_000_000.")
    cr = _client.call("keywords", "add", payload)
    added = cr.result.get("AddResults", [])
    return _result_with_units(cr, {"added": added, "created_count": len(added)})


@mcp.tool()
def update_keywords(
    keywords: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Update keyword text or bids.

    Args:
        keywords: List of objects with Id + fields to change:
            - Id (int): keyword ID (required)
            - Keyword (str, optional): new keyword phrase
            - Bid (int, optional): new search bid in MICROS
            - ContextBid (int, optional): new YAN bid in MICROS
            - UserParam1 (str, optional): updated custom param 1
            - UserParam2 (str, optional): updated custom param 2

        confirm: True to execute; False returns dry-run plan.

    MONEY NOTE: Bid and ContextBid are in MICROS (1 RUB = 1_000_000).
    """
    payload = {"Keywords": keywords}
    if not confirm:
        return _dry_run("keywords", "update", payload,
                        "MONEY: Bid/ContextBid in MICROS (1 RUB = 1_000_000).")
    cr = _client.call("keywords", "update", payload)
    return _result_with_units(cr, {"results": cr.result.get("UpdateResults", [])})


@mcp.tool()
def delete_keywords(keyword_ids: list[int], confirm: bool = False) -> dict:
    """
    Permanently delete keywords from ad groups.

    Args:
        keyword_ids: List of keyword IDs to delete.
        confirm: True to delete; False returns dry-run plan.
    """
    payload = {"SelectionCriteria": {"Ids": keyword_ids}}
    if not confirm:
        return _dry_run("keywords", "delete", payload)
    cr = _client.call("keywords", "delete", payload)
    return _result_with_units(cr, {"result": cr.result})


@mcp.tool()
def set_keyword_bids(
    bids: list[dict],
    confirm: bool = False,
) -> dict:
    """
    Set search and/or network bids for keywords (bulk bid adjustment).

    Prefer this over update_keywords when you only need to change bids —
    it uses the dedicated bids service and is more efficient.

    Args:
        bids: List of bid objects:
            - KeywordId (int): keyword ID (required)
            - SearchBid (int): search network bid in MICROS (e.g. 30_000_000 = 30 RUB)
            - NetworkBid (int, optional): YAN bid in MICROS

        confirm: True to execute; False returns dry-run plan.

    MONEY NOTE: All bids are in MICROS (1 RUB = 1_000_000).
                30 RUB = 30_000_000. Do NOT confuse with RUB values.
    """
    payload = {"KeywordBids": bids}
    if not confirm:
        return _dry_run("bids", "set", payload,
                        "MONEY: Bids in MICROS (1 RUB = 1_000_000). 30 RUB = 30_000_000.")
    cr = _client.call("bids", "set", payload)
    return _result_with_units(cr, {"result": cr.result})


@mcp.tool()
def add_negative_keywords(
    campaign_updates: list[dict] | None = None,
    ad_group_updates: list[dict] | None = None,
    confirm: bool = False,
) -> dict:
    """
    Add negative (minus) keywords to campaigns or ad groups.

    Sets the COMPLETE list of negative keywords — merges with existing ones.
    First call list_ad_groups or list_campaigns to get current NegativeKeywords,
    then include existing + new ones in your update.

    Args:
        campaign_updates: List of campaign negative keyword updates:
            [{"Id": <campaign_id>, "NegativeKeywords": {"Items": ["слово1", "слово2"]}}]
        ad_group_updates: List of ad group negative keyword updates:
            [{"Id": <adgroup_id>, "NegativeKeywords": {"Items": ["слово1", "слово2"]}}]

        confirm: True to execute; False returns dry-run plan.

    IMPORTANT: This REPLACES the current negative keyword list for each object.
               To add incrementally: first read current list, merge, then update.
    SYNTAX: Negative keywords must NOT have the minus sign — just the word/phrase.
            E.g. Items: ["бесплатно", "своими руками", "скачать"]
    """
    if not campaign_updates and not ad_group_updates:
        raise ValueError("Provide campaign_updates or ad_group_updates")

    results = {}
    payloads_preview = {}

    if campaign_updates:
        payload = {"Campaigns": campaign_updates}
        payloads_preview["campaigns"] = payload
        if confirm:
            cr = _client.call("campaigns", "update", payload)
            results["campaign_results"] = cr.result.get("UpdateResults", [])

    if ad_group_updates:
        payload = {"AdGroups": ad_group_updates}
        payloads_preview["adgroups"] = payload
        if confirm:
            cr = _client.call("adgroups", "update", payload)
            results["adgroup_results"] = cr.result.get("UpdateResults", [])

    if not confirm:
        return {
            "dry_run": True,
            "env": _env_tag(),
            "would_call": payloads_preview,
            "note": "Pass confirm=True to execute. "
                    "REPLACES current list — include existing + new keywords together.",
        }

    return {"dry_run": False, "env": _env_tag(), **results}


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
