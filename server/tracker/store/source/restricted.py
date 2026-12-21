"""Reads only a restricted namespace serves: core incidents, support
escalations, customers, Slack threads and the cloud instances a release
runs on. Each statement carries its table's scope clause: the rows the
namespace's declared audience reaches.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

from server.tracker.domain.catalogue import (
    INCIDENT_HEAD,
    RCA_PART,
    RCA_SHOWN,
    TEMPLATES,
    parts_lacking,
)
from server.tracker.domain.columns import INSTANCE_VERSION, INSTANCES
from server.tracker.domain.contract import SETTING_INPUT, ContractReport, lacking_in
from server.tracker.domain.current import normalise_version, version_match_sql
from server.tracker.domain.errors import NotProvided
from server.tracker.domain.item_ids import legacy_id
from server.tracker.domain.scope import restricted_repo
from server.tracker.store.source.base import SourceBase, no_rows
from server.tracker.store.source.rows import doc_row, str_list, upstream_dt
from server.tracker.store.source.sql import KIND_TABLES, all_tokens, text_match, text_tokens

# `top_function` values that are the crash machinery, not the crashing code
INCIDENT_NOISE_FRAMES: tuple[str, ...] = (
    "src/Common/Exception.cpp",
    "src/Common/SignalHandlers.cpp",
    "src/Common/AllocationInterceptors.cpp",
    "src/Common/StackTrace.cpp",
)

# How the incident's recorded root cause (`catalogue.RCA_PART`, `RCA_SHOWN`) is read:
# arrays of refs, a LowCardinality confidence high | medium | low, free-text notes
_RCA_SELECT = {"rca_notes": "substring(rca_notes, 1, 600) AS rca_notes"}
_RCA_TEXT = frozenset({"rca_confidence", "rca_notes"})


def _instances_view(inst: dict[str, Any], counted: dict[str, Any]) -> dict[str, Any]:
    """A customer's instance counts, versions, tiers and clouds, from one aggregate row
    over the current rows, and what it counted."""
    return {
        "count": int(inst.get("instances") or 0),
        "running": int(inst.get("running") or 0),
        "versions": sorted(v for v in str_list(inst.get("versions")) if v)[-8:],
        "tiers": sorted(v for v in str_list(inst.get("tiers")) if v),
        "clouds": sorted(v for v in str_list(inst.get("clouds")) if v),
        "snapshot_at": upstream_dt(inst.get("snapshot_at")),
        "counted": counted,
    }


def _incident_row(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "incident_id": str(r.get("incident_id") or ""),
        "title": str(r.get("title") or "")[:140],
        "status": str(r.get("status") or ""),
        "created_at": upstream_dt(r.get("created_at")),
        "resolved_at": upstream_dt(r.get("resolved_at")),
        "url": str(r.get("url") or ""),
    }


def _rca_columns(report: ContractReport | None, parts: Mapping[str, list[str]]) -> list[str]:
    """The root-cause columns an incident's head read selects: none when the `rca` part is
    lacking, else its three and each shown column the source has. A column the source
    lacks is left out of the row, never read as its default."""
    if "rca" in parts:
        return []
    missing = set(lacking_in(report, RCA_SHOWN))
    return [need.partition(".")[2] for need in (*RCA_PART, *RCA_SHOWN) if need not in missing]


class RestrictedReads(SourceBase):
    """Readers of the restricted tables; each passes `_require_restricted`."""

    def _area_conds(
        self, component: str, path_prefix: str, term: str, path_col: str
    ) -> tuple[list[str], dict[str, Any]]:
        """The OR of the area's predicates, each keyed or index-served:
        component equality, a path prefix on `path_col`, and the text index
        over title / body for the term's tokens (all tokens required)."""
        conds: list[str] = []
        params: dict[str, Any] = {}
        if component:
            conds.append("primary_component = {component:String}")
            params["component"] = component
        if path_prefix and path_col:
            conds.append(f"startsWith({path_col}, {{prefix:String}})")
            params["prefix"] = path_prefix
        toks = text_tokens(term)
        if toks and len(" ".join(toks)) >= 4:
            conds.append(text_match(toks, params))
        return conds, params

    async def incidents_in_area(
        self,
        org: str,
        ns: str,
        *,
        component: str = "",
        path_prefix: str = "",
        term: str = "",
        days: int = 90,
        untested: bool = False,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Core incidents (production crashes / logical errors) in an area:
        by component, by the crashing frame's path prefix (`top_function`
        holds the first src/ path of the stack trace), or by text; newest
        first; `untested` keeps those whose fix carried no test. Restricted."""
        self._require_restricted("incidents")
        conds, params = self._area_conds(component, path_prefix, term, "top_function")
        if not conds:
            return []
        scope = await self._restricted_scope("core_incidents")
        # the area is any of its conditions; the filters below narrow it, so
        # they are AND-ed onto the group, never OR-ed into it
        narrow: list[str] = []
        if path_prefix:
            # 892 of 1,642 incidents (live) name the exception or signal
            # handler as their first src/ frame: a path read must not match them
            narrow.append("top_function NOT IN {noise:Array(String)}")
            params["noise"] = list(INCIDENT_NOISE_FRAMES)
        if untested:
            narrow.append("ifNull(has_test, 0) = 0")
        sql = f"""
            SELECT source_id, url, title, severity_level, error_type, error_name, signal,
                   top_function, primary_component, has_test, created_at, closed_at,
                   time_to_fix_days
            FROM {self.db}.core_incidents FINAL
            WHERE {scope} AND created_at >= now64(3) - INTERVAL {{days:UInt32}} DAY
              AND ({" OR ".join(conds)}){"".join(f" AND {c}" for c in narrow)}
            ORDER BY multiIf(severity_level = 'critical', 0, severity_level = 'major', 1, 2),
                     created_at DESC
            LIMIT {{limit:UInt32}}
        """
        params.update({"days": self._window(days), "limit": max(1, min(int(limit), 50))})
        rows = await self._rows(
            "incidents_area", sql, params, cache_key=params, budget_ms=self._text_budget()
        )
        return [doc_row(r, "core_incident") for r in rows]

    async def escalations_in_area(
        self,
        org: str,
        ns: str,
        *,
        component: str = "",
        path_prefix: str = "",
        term: str = "",
        days: int = 90,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Support escalations in an area — the customer-facing side of a
        feature's history — newest first, most severe first. Escalations carry
        coarse components upstream (DataPlane, Core, ControlPlane: verified
        live), so a server component name is searched as text too.
        Restricted."""
        self._require_restricted("escalations")
        conds, params = self._area_conds(component, "", term or component, "")
        if not conds:
            return []
        scope = await self._restricted_scope("support_cases")
        sql = f"""
            SELECT source_id, url, title, severity, severity_level, primary_component, org_name,
                   spoken_name, cloud_provider, cloud_region, cloud_tier, version_affected,
                   error_name, has_test, created_at, closed_at, first_response_days
            FROM {self.db}.support_cases FINAL
            WHERE {scope} AND created_at >= now64(3) - INTERVAL {{days:UInt32}} DAY
              AND ({" OR ".join(conds)})
            ORDER BY multiIf(severity_level = 'critical', 0, severity_level = 'medium', 1, 2),
                     created_at DESC
            LIMIT {{limit:UInt32}}
        """
        params.update({"days": self._window(days), "limit": max(1, min(int(limit), 50))})
        rows = await self._rows(
            "escalations_area", sql, params, cache_key=params, budget_ms=self._text_budget()
        )
        return [doc_row(r, "support_case") for r in rows]

    async def customers_in_area(
        self,
        org: str,
        ns: str,
        *,
        component: str = "",
        path_prefix: str = "",
        term: str = "",
        days: int = 365,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Which customers escalated in this area, how often, how severely,
        how recently — the prioritisation view. Restricted."""
        self._require_restricted("customers")
        conds, params = self._area_conds(component, "", term or component, "")
        if not conds:
            return []
        scope = await self._restricted_scope("support_cases")
        sql = f"""
            SELECT org_name, count() AS cases,
                   countIf(severity_level = 'critical') AS critical,
                   countIf(closed_at <= toDateTime64(0, 3)) AS open,
                   max(created_at) AS last_case, groupArray(3)(source_id) AS examples,
                   arrayDistinct(groupArray(version_affected)) AS versions
            FROM {self.db}.support_cases FINAL
            WHERE {scope} AND org_name != ''
              AND created_at >= now64(3) - INTERVAL {{days:UInt32}} DAY
              AND ({" OR ".join(conds)})
            GROUP BY org_name
            ORDER BY critical DESC, cases DESC, last_case DESC
            LIMIT {{limit:UInt32}}
        """
        params.update({"days": self._window(days), "limit": max(1, min(int(limit), 50))})
        rows = await self._rows(
            "customers_area", sql, params, cache_key=params, budget_ms=self._text_budget()
        )
        return [
            {
                "org_name": str(r.get("org_name") or ""),
                "cases": int(r.get("cases") or 0),
                "critical": int(r.get("critical") or 0),
                "open": int(r.get("open") or 0),
                "last_case": upstream_dt(r.get("last_case")),
                "examples": str_list(r.get("examples")),
                "versions": [v for v in str_list(r.get("versions")) if v],
            }
            for r in rows
        ]

    async def escalation_context(
        self, org: str, ns: str, *, number: int, limit: int = 20
    ) -> dict[str, Any]:
        """One escalation, everything the graph links to it (issues, PRs,
        incidents, Slack threads, either direction), and the cloud instances
        it names. Restricted. Without an escalation repository no number names
        an escalation: `NotProvided`, which the router's `needs` normally answers first."""
        self._require_restricted("escalation context")
        repo = restricted_repo("escalation")
        if not repo:
            raise NotProvided([SETTING_INPUT + "escalation"])
        return await self._doc_context(
            "support_cases",
            f"{repo}#{int(number)}",
            limit,
            await self._parts_lacking("escalation_context"),
        )

    async def incident_context(
        self, org: str, ns: str, *, number: int, limit: int = 20
    ) -> dict[str, Any]:
        """One core incident, the PRs that fix it and their backports, its
        lifecycle row when the number is an INC id. The incident is read when the
        source has its table and an incident repository is configured, the lifecycle
        row when the source has the lifecycle table; with neither the source provides
        nothing for it (`NotProvided`, which the router's `needs` normally answers
        first). Without the incident, the parts read with it are named. A lifecycle
        table the audience does not reach is left out and named under `not_provided`.
        Restricted."""
        self._require_restricted("incident context")
        template = TEMPLATES["incident_context"]
        report, held = await self._inputs()
        if lacking := lacking_in(report, (), any_of=template.needs_any, settings_set=held):
            raise NotProvided(lacking)
        parts = parts_lacking(template, report, settings_set=held)
        life: list[str] = []
        if lacking_in(report, INCIDENT_HEAD, settings_set=held):
            # the lifecycle row is the whole answer, and read; what the incident carries
            # is named, never left out unsaid
            ctx: dict[str, Any] = {
                "not_provided": {p: miss for p, miss in parts.items() if p != "lifecycle"}
            }
        else:
            repo = restricted_repo("incident")
            ctx = await self._doc_context(
                "core_incidents", f"{repo}#{int(number)}", limit, parts, _rca_columns(report, parts)
            )
            # beside the incident the lifecycle row is a part, left out when its table is
            # not known to be there; with no incident found it is the whole answer
            life = (
                parts.get("lifecycle", [])
                if ctx
                else lacking_in(report, ("slack_incidents",), settings_set=held)
            )
        if life:
            ctx.setdefault("not_provided", {})["lifecycle"] = life
            return ctx
        scope = await self._restricted_scope_or_none("slack_incidents")
        if scope is None:
            # the lifecycle is a part only beside a found incident; with none, the
            # refused lifecycle read is the whole answer
            if "doc" not in ctx:
                raise self._unreached("slack_incidents", ["audience:slack_incidents"])
            ctx.setdefault("not_provided", {})["lifecycle"] = ["audience:slack_incidents"]
            return ctx
        rows = await self._rows(
            "slack_incident",
            f"""SELECT channel_name, incident_id, title, status, lifecycle_state, urgency,
                       created_at, resolved_at, mttr_seconds, affected_orgs, affected_instances,
                       rca_status, url
                FROM {self.db}.slack_incidents FINAL
                WHERE incident_id = {{inc:String}} AND {scope} LIMIT 1""",
            {"inc": f"INC-{int(number)}"},
            cache_key=["inc", number],
            budget_ms=self._text_budget(),
        )
        if rows:
            r = rows[0]
            ctx["lifecycle"] = {
                "incident_id": str(r.get("incident_id") or ""),
                "status": str(r.get("status") or ""),
                "lifecycle_state": str(r.get("lifecycle_state") or ""),
                "urgency": str(r.get("urgency") or ""),
                "created_at": upstream_dt(r.get("created_at")),
                "resolved_at": upstream_dt(r.get("resolved_at")),
                "mttr_seconds": int(r.get("mttr_seconds") or 0),
                "affected_orgs": str_list(r.get("affected_orgs"))[:10],
                "affected_instances": len(str_list(r.get("affected_instances"))),
                "rca_status": str(r.get("rca_status") or ""),
                "url": str(r.get("url") or ""),
            }
        return ctx

    async def _doc_context(
        self,
        table: str,
        source_id: str,
        limit: int,
        lacking: dict[str, list[str]],
        rca: Sequence[str] = (),
    ) -> dict[str, Any]:
        """One record of `table`, its graph and the instances it names; the parts in
        `lacking` are left out and named. An incident carries its recorded root cause
        (about one incident in five has a confidence): the `rca` columns, read with the
        head."""
        kind = next(k for k, t in KIND_TABLES.items() if t == table)
        extra = "".join(f", {_RCA_SELECT.get(c, c)}" for c in rca)
        # The head first, under the audience's clause: the edges and mentions are
        # read by its id only once the namespace may see it
        scope = await self._restricted_scope(table)
        head = await self._rows(
            "doc_head",
            f"""SELECT id, source_id, url, title, severity_level, primary_component, created_at,
                       closed_at, substring(body, 1, 1200) AS excerpt{extra}
                FROM {self.db}.{table} FINAL WHERE source_id = {{sid:String}}
                  AND {scope} LIMIT 1""",
            {"sid": source_id},
            cache_key=[table, source_id],
        )
        if not head:
            return {}
        doc = head[0]
        # the record's row id and the id its writers derive: it has no visibility form
        ids = sorted({str(doc.get("id") or ""), str(legacy_id(kind, source_id))} - {""})
        # every relation the registry spells, each answered by its name; rows of
        # one relation and other end are one link, so the limit counts links
        spellings, relations = await self._relation_arrays()
        edge_limit = max(1, min(int(limit) * 3, 120))
        # an optional table: a source without it, or not known to have it,
        # leaves the instances out and names them
        mentions_read = (
            self._rows(
                "doc_instances",
                f"""SELECT spoken_name, instance_id, mention_count
                    FROM {self.db}.rel_instance_mentions
                    WHERE from_id IN {{ids:Array(UUID)}} ORDER BY mention_count DESC LIMIT 10""",
                {"ids": ids},
                cache_key=["mentions", ids],
            )
            if "instances" not in lacking
            else no_rows()
        )
        edges_read = (
            self._rows(
                "doc_edges",
                f"""SELECT transform(e.rel_type, {{spellings:Array(String)}},
                                     {{names:Array(String)}}, '') AS relation,
                           if(e.from_id IN {{ids:Array(UUID)}}, 'out', 'in') AS direction,
                           if(direction = 'out', e.to_type, e.from_type) AS other_type,
                           if(direction = 'out', e.to_id, e.from_id) AS other_id
                    FROM {self.db}.edges AS e
                    WHERE (e.from_id IN {{ids:Array(UUID)}} OR e.to_id IN {{ids:Array(UUID)}})
                      AND e.rel_type IN {{spellings:Array(String)}}
                    GROUP BY relation, direction, other_type, other_id
                    LIMIT {{limit:UInt32}}""",
                {"ids": ids, "spellings": spellings, "names": relations, "limit": edge_limit},
                cache_key=["edges", ids, edge_limit, spellings, relations],
            )
            if spellings
            else no_rows()
        )
        linked, mentions = await asyncio.gather(
            edges_read,
            mentions_read,
        )
        far = {
            str(e["other_id"]): str(e.get("other_type") or "") for e in linked if e.get("other_id")
        }
        resolved = await self._resolve_far(
            dict(sorted(far.items())[:120]), tag="doc_resolve", cols="id, source_id, url, title"
        )
        # one link held under two forms of an end (the head's two ids, or a moved item's
        # earlier and current ones) is answered once
        found: dict[tuple[str, str, str], dict[str, str]] = {}
        for e in linked:
            other = resolved.get(str(e.get("other_id")))
            if not other:
                continue
            link = {
                "rel_type": str(e.get("relation") or ""),
                "direction": str(e.get("direction") or ""),
                "kind": str(other.get("kind") or e.get("other_type") or ""),
                "source_id": str(other.get("source_id") or ""),
                "title": str(other.get("title") or "")[:140],
                "url": str(other.get("url") or ""),
            }
            found.setdefault((link["rel_type"], link["direction"], link["source_id"]), link)
        links = sorted(found.values(), key=lambda x: (x["rel_type"], x["kind"], x["source_id"]))
        out: dict[str, Any] = {
            "doc": {
                "source_id": str(doc.get("source_id") or ""),
                "url": str(doc.get("url") or ""),
                "title": str(doc.get("title") or ""),
                "severity": str(doc.get("severity_level") or ""),
                "component": str(doc.get("primary_component") or ""),
                "created_at": upstream_dt(doc.get("created_at")),
                "closed_at": upstream_dt(doc.get("closed_at")),
                "excerpt": str(doc.get("excerpt") or ""),
            },
            "links": links[: max(1, int(limit)) * 2],
        }
        if "instances" not in lacking:
            out["instances"] = [
                {
                    "spoken_name": str(m.get("spoken_name") or ""),
                    "instance_id": int(m.get("instance_id") or 0),
                    "mentions": int(m.get("mention_count") or 0),
                }
                for m in mentions
            ]
        if rca and str(doc.get("rca_confidence") or ""):
            out["rca"] = {
                c.removeprefix("rca_"): (
                    str(doc.get(c) or "")[:600] if c in _RCA_TEXT else str_list(doc.get(c))
                )
                for c in rca
            }
        if lacking:
            out["not_provided"] = lacking
        return out

    async def customer_state(
        self, org: str, ns: str, *, org_name: str, days: int = 365, limit: int = 10
    ) -> dict[str, Any]:
        """A customer across channels: their escalations (newest, most
        severe first), their cloud instances (count, versions, tiers,
        states) and the incidents that affected them. Each is a part of the
        answer, read only when the source holds its inputs and the audience reaches
        its table, else left out and named under `not_provided`. With none reached,
        `AudienceRequired`; with no part left to read, `NotProvided` naming what each
        lacks, its refusals included. Restricted."""
        self._require_restricted("customer state")
        toks = text_tokens(org_name)
        if not toks:
            return {}
        parts = {
            "escalations": "support_cases",
            "instances": INSTANCES,
            "incidents": "slack_incidents",
        }
        scopes = {part: await self._restricted_scope_or_none(t) for part, t in parts.items()}
        refused = {part: [f"audience:{parts[part]}"] for part, sql in scopes.items() if sql is None}
        if len(refused) == len(parts):
            raise self._unreached(
                "the customer's tables", [need for needs in refused.values() for need in needs]
            )
        lim = max(1, min(int(limit), 50))
        tp: dict[str, Any] = {}
        org_match = all_tokens("org_name", toks, tp)
        org_any = all_tokens("o", toks, tp)
        window = {**tp, "days": self._window(days), "limit": lim}
        # an absent part is never an empty one: "no escalations" is not stated from a
        # read the source lacks or the audience refused
        left_out = {**refused, **await self._parts_lacking("customer_state")}
        if len(left_out) == len(parts):
            # every part lacking or refused, not all refused (above): the source provides
            # nothing for the customer, never a name alone
            raise NotProvided(list(dict.fromkeys(n for part in parts for n in left_out[part])))
        reads = {
            "escalations": lambda: self._rows(
                "customer_cases",
                f"""SELECT source_id, url, title, severity_level, primary_component, spoken_name,
                           version_affected, cloud_provider, created_at, closed_at, org_name
                    FROM {self.db}.support_cases FINAL
                    WHERE {scopes["escalations"]} AND {org_match}
                      AND created_at >= now64(3) - INTERVAL {{days:UInt32}} DAY
                    ORDER BY multiIf(severity_level = 'critical', 0,
                                     severity_level = 'medium', 1, 2), created_at DESC
                    LIMIT {{limit:UInt32}}""",
                window,
                cache_key=["cases", toks, days, lim],
            ),
            "instances": lambda: self._customer_instances(scopes["instances"], org_match, tp, toks),
            "incidents": lambda: self._rows(
                "customer_incidents",
                f"""SELECT incident_id, title, status, created_at, resolved_at, url
                    FROM {self.db}.slack_incidents FINAL
                    WHERE {scopes["incidents"]} AND arrayExists(o -> {org_any}, affected_orgs)
                      AND created_at >= now64(3) - INTERVAL {{days:UInt32}} DAY
                    ORDER BY created_at DESC LIMIT {{limit:UInt32}}""",
                window,
                cache_key=["cust_inc", toks, days, lim],
            ),
        }
        got = await self._read_parts(reads, left_out)
        out: dict[str, Any] = {"org_name": org_name}
        if "escalations" in got:
            out["escalations"] = [doc_row(r, "support_case") for r in got["escalations"]]
        if "instances" in got:
            out["instances"] = got["instances"][0] if got["instances"] else {}
        if "incidents" in got:
            out["incidents"] = [_incident_row(r) for r in got["incidents"]]
        if left_out:
            out["not_provided"] = left_out
        return out

    async def _customer_instances(
        self, scope: str | None, org_match: str, tp: dict[str, Any], toks: list[str]
    ) -> list[dict[str, Any]]:
        """The customer's instances part (`_instances_view`) from one aggregate row over
        the current rows of the instances whose `org_match` holds."""
        cur = await self._current(INSTANCES)
        current = cur.sql(
            "org_name",
            "state",
            INSTANCE_VERSION,
            "tier",
            "cloud",
            key_filter=cur.keys_where(org_match),
        )
        rows = await self._rows(
            "customer_instances",
            f"""SELECT count() AS instances, countIf(state = 'running') AS running,
                       arrayDistinct(groupArray({INSTANCE_VERSION})) AS versions,
                       arrayDistinct(groupArray(tier)) AS tiers,
                       arrayDistinct(groupArray(cloud)) AS clouds,
                       max(snapshot_at) AS snapshot_at
                FROM {current}
                WHERE {scope} AND {org_match}""",
            {**tp, **cur.params},
            cache_key=["instances", toks, cur.tier_applies],
            budget_ms=self._text_budget(),
        )
        return [_instances_view(r, cur.counted) for r in rows]

    async def slack_threads_matching(
        self,
        org: str,
        ns: str,
        *,
        term: str = "",
        channel: str = "",
        days: int = 90,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Slack incident / on-call / release / project threads whose title or
        body carries every token of `term`, optionally in one channel prefix,
        humans first, most replied first. Restricted."""
        self._require_restricted("slack threads")
        toks = text_tokens(term)
        conds = ["created_at >= now64(3) - INTERVAL {days:UInt32} DAY", "is_bot = 0"]
        params: dict[str, Any] = {"days": self._window(days), "limit": max(1, min(int(limit), 50))}
        matched = len(" ".join(toks)) >= 3
        if matched:
            conds.append(text_match(toks, params))
        if channel:
            conds.append("startsWith(channel_name, {channel:String})")
            params["channel"] = channel
        if not matched and not channel:
            return []
        conds.insert(0, await self._restricted_scope("slack_threads"))
        sql = f"""
            SELECT source_id, url, title, channel_name, reply_count, participants, severity_level,
                   created_at, substring(body, 1, 300) AS excerpt
            FROM {self.db}.slack_threads FINAL
            WHERE {" AND ".join(conds)}
            ORDER BY reply_count DESC, created_at DESC
            LIMIT {{limit:UInt32}}
        """
        rows = await self._rows(
            "slack_threads", sql, params, cache_key=params, budget_ms=self._text_budget()
        )
        return [
            {
                "source_id": str(r.get("source_id") or ""),
                "url": str(r.get("url") or ""),
                "title": str(r.get("title") or "")[:160],
                "channel": str(r.get("channel_name") or ""),
                "replies": int(r.get("reply_count") or 0),
                "participants": len(str_list(r.get("participants"))),
                "severity": str(r.get("severity_level") or ""),
                "created_at": upstream_dt(r.get("created_at")),
                "excerpt": str(r.get("excerpt") or "")[:300],
            }
            for r in rows
        ]

    async def version_exposure(
        self, org: str, ns: str, *, version: str, limit: int = 20
    ) -> dict[str, Any]:
        """Who runs a release: the current instances whose version matches it
        (`current.VERSION_RULE`), by tier / cloud / state, and the customers with the most
        instances on it — the blast radius of a regression in it. Each instance counts
        once, from its latest snapshot, and a retired or non-production one is left out
        (`current.CURRENT`); the answer says what it counted. The running count, the tier
        breakdown and the top customers are parts of the answer, each left out and named
        when the source lacks a column it counts or groups by. Restricted."""
        self._require_restricted("version exposure")
        v = normalise_version(version)
        if not v:
            return {}
        scope = await self._restricted_scope(INSTANCES)
        lim = max(1, min(int(limit), 50))
        lacking = await self._parts_lacking("version_exposure")
        cur = await self._current(INSTANCES)
        match = version_match_sql(INSTANCE_VERSION)
        # only the instances with a matching row in the window are grouped
        keys = cur.keys_where(match)
        params = {"v": v, **cur.params}
        held = "running" not in lacking
        running = "countIf(state = 'running') AS running, " if held else ""
        totals = [INSTANCE_VERSION, "org_id", *(["state"] if held else [])]
        reads = {
            "totals": lambda: self._rows(
                "exposure_totals",
                f"""
                SELECT count() AS instances, {running}
                       uniqExact(org_id) AS orgs, max(snapshot_at) AS snapshot_at
                FROM {cur.sql(*totals, key_filter=keys)}
                WHERE {scope} AND {match}""",
                params,
                cache_key=["exp_t", v, held, cur.tier_applies],
                budget_ms=self._text_budget(),
            ),
            "by_tier": lambda: self._rows(
                "exposure_tiers",
                f"""
                SELECT tier, cloud, state, count() AS instances
                FROM {cur.sql(INSTANCE_VERSION, "tier", "cloud", "state", key_filter=keys)}
                WHERE {scope} AND {match}
                GROUP BY tier, cloud, state ORDER BY instances DESC LIMIT 24""",
                params,
                cache_key=["exp_tiers", v, cur.tier_applies],
                budget_ms=self._text_budget(),
            ),
            "top_orgs": lambda: self._rows(
                "exposure_orgs",
                f"""
                SELECT org_name, count() AS instances, arrayDistinct(groupArray(tier)) AS tiers
                FROM {cur.sql(INSTANCE_VERSION, "org_name", "tier", key_filter=keys)}
                WHERE {scope} AND {match} AND org_name != ''
                GROUP BY org_name ORDER BY instances DESC LIMIT {{limit:UInt32}}""",
                {**params, "limit": lim},
                cache_key=["exp_orgs", v, lim, cur.tier_applies],
                budget_ms=self._text_budget(),
            ),
        }
        got = await self._read_parts(reads, lacking)
        t = got["totals"][0] if got["totals"] else {}
        out: dict[str, Any] = {
            "version": v,
            "instances": int(t.get("instances") or 0),
            "orgs": int(t.get("orgs") or 0),
            "snapshot_at": upstream_dt(t.get("snapshot_at")),
            "counted": cur.counted,
        }
        if held:
            out["running"] = int(t.get("running") or 0)
        if "by_tier" in got:
            out["by_tier"] = [
                {
                    "tier": str(r.get("tier") or ""),
                    "cloud": str(r.get("cloud") or ""),
                    "state": str(r.get("state") or ""),
                    "instances": int(r.get("instances") or 0),
                }
                for r in got["by_tier"]
            ]
        if "top_orgs" in got:
            out["top_orgs"] = [
                {
                    "org_name": str(r.get("org_name") or ""),
                    "instances": int(r.get("instances") or 0),
                    "tiers": sorted(x for x in str_list(r.get("tiers")) if x),
                }
                for r in got["top_orgs"]
            ]
        if lacking:
            out["not_provided"] = lacking
        return out

    async def version_limits(
        self, org: str, ns: str, *, version: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        """Current instances that carry a version cap (`has_version_limit`) and the
        reason — incident-driven pins a release manager must know about; optionally
        those whose cap matches `version` (`current.VERSION_RULE`). Each instance counts
        once, from its latest snapshot, and a retired or non-production one is left out;
        each row says what it counted. Restricted."""
        self._require_restricted("version limits")
        scope = await self._restricted_scope(INSTANCES)
        cur = await self._current(INSTANCES)
        v = normalise_version(version)
        capped = "has_version_limit = 1"
        if v:
            # `version_limit_max` is empty on most capped instances (the reason text
            # carries the link); a version narrows only where it is set
            capped += f" AND (version_limit_max = '' OR {version_match_sql('version_limit_max')})"
        current = cur.sql(
            "has_version_limit",
            "version_limit_max",
            "version_limit_reason",
            "org_id",
            "org_name",
            key_filter=cur.keys_where(capped),
        )
        sql = f"""
            SELECT version_limit_reason, version_limit_max, count() AS instances,
                   uniqExact(org_id) AS orgs, arrayDistinct(groupArray(3)(org_name)) AS examples,
                   max(snapshot_at) AS snapshot_at
            FROM {current}
            WHERE {scope} AND {capped}
            GROUP BY version_limit_reason, version_limit_max
            ORDER BY instances DESC
            LIMIT {{limit:UInt32}}
        """
        lim = max(1, min(int(limit), 50))
        rows = await self._rows(
            "version_limits",
            sql,
            {"v": v, "limit": lim, **cur.params},
            cache_key=["limits", v, lim, cur.tier_applies],
            budget_ms=self._text_budget(),
        )
        return [
            {
                "reason": str(r.get("version_limit_reason") or "")[:200],
                "max": str(r.get("version_limit_max") or ""),
                "instances": int(r.get("instances") or 0),
                "orgs": int(r.get("orgs") or 0),
                "examples": [x for x in str_list(r.get("examples")) if x],
                "snapshot_at": upstream_dt(r.get("snapshot_at")),
                "counted": cur.counted,
            }
            for r in rows
        ]
