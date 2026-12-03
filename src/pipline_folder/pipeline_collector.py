from __future__ import annotations

import json
from typing import Any, Dict, Optional

from api_folder.api_module import APIKeyManager
from db_folder.db_connection import ConnectionDB
from pipline_folder.graph_export import (
    pipeline_spec_from_graph,
)
from pipline_folder.graph_executor import (
    build_execution_plan,
    connections_with_ports,
)
from pipline_folder.graph_slots import step_slots_by_node_id

# ── SQL fragments aligned with BrAIniac's Prisma schema ──────────────────────
# Tables: "User", "Project", "Pipeline", "NodeType", "Tool", "Node", "Edge"
# All CHAR(N) name fields are TRIMmed; PKs aliased to legacy short names.

_PIPELINE_COLS = """
    p.pipeline_id        AS id,
    TRIM(p.name)         AS name,
    p.max_time,
    p.max_cost,
    p.max_reject         AS max_fail_percent,
    p.score,
    NULL::text           AS report,
    TRIM(pr.name)        AS project_name
"""

_NODE_COLS = """
    n.node_id                          AS id,
    n.fk_pipeline_id                   AS pipeline_id,
    n.fk_type_id                       AS type_id,
    n.fk_sub_pipeline                  AS nested_pipeline_id,
    n.top_k,
    n.output_json::text                AS node_config,
    n.ui_json->>'label'                AS report,
    TRIM(np.name)                      AS nested_pipeline_name,
    TRIM(nt.name)                      AS type_name,
    TRIM(nt.desc)                      AS type_description,
    nt.config_json::text               AS tool_config,
    TRIM(t.name)                       AS tool_name
"""

_NODE_JOINS = """
    LEFT JOIN "Pipeline"  np ON np.pipeline_id = n.fk_sub_pipeline
    JOIN      "NodeType"  nt ON nt.type_id     = n.fk_type_id
    JOIN      "Tool"       t ON t.tool_id      = nt.fk_tool_id
"""


def parse_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value.strip())
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def connections_with_step_slots(
    nodes: list[dict[str, Any]], links: list[dict[str, Any]]
) -> list[dict[str, int]]:
    slot = step_slots_by_node_id(nodes)
    return [
        {"from_step": slot[link["from_node"]], "to_step": slot[link["to_node"]]}
        for link in links
    ]


def blocks_ordered_with_slots(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Устаревший формат blocks (без node_config). Оставлен для совместимости."""
    slot = step_slots_by_node_id(nodes)
    ordered = sorted(nodes, key=lambda n: n["id"])
    return [
        {
            "step_slot": slot[n["id"]],
            "name": n["type_name"],
            "description": n.get("type_description"),
            "tool": n["tool_name"],
        }
        for n in ordered
    ]


class PipelineCollector:
    def __init__(
        self, db_conn: ConnectionDB, api_manager: APIKeyManager, api_key: str
    ):
        self.db_conn = db_conn
        self.api_manager = api_manager
        self.api_key = api_key

    async def _authenticate(self) -> dict:
        return await self.api_manager.authenticate(self.api_key)

    async def get_pipelines(self, project_name: str | None = None):
        user = await self._authenticate()
        pname = project_name.strip() if project_name else None
        if pname == "":
            pname = None

        if pname:
            return await self.db_conn.fetch(
                f"""
                SELECT {_PIPELINE_COLS}
                FROM "Pipeline" p
                JOIN "Project" pr ON pr.project_id = p.fk_project_id
                WHERE pr.fk_user_id = $1 AND TRIM(pr.name) = $2
                ORDER BY TRIM(p.name)
                """,
                user["id"],
                pname,
            )

        return await self.db_conn.fetch(
            f"""
            SELECT {_PIPELINE_COLS}
            FROM "Pipeline" p
            JOIN "Project" pr ON pr.project_id = p.fk_project_id
            WHERE pr.fk_user_id = $1
            ORDER BY TRIM(pr.name), TRIM(p.name)
            """,
            user["id"],
        )

    async def get_project_names(self) -> list[str]:
        user = await self._authenticate()
        rows = await self.db_conn.fetch(
            """
            SELECT TRIM(pr.name) AS name
            FROM "Project" pr
            WHERE pr.fk_user_id = $1
            ORDER BY TRIM(pr.name)
            """,
            user["id"],
        )
        return [r["name"] for r in rows]

    async def find_pipelines_by_name(self, query_substring: str):
        user = await self._authenticate()
        pattern = f"%{query_substring.strip()}%"
        return await self.db_conn.fetch(
            f"""
            SELECT {_PIPELINE_COLS}
            FROM "Pipeline" p
            JOIN "Project" pr ON pr.project_id = p.fk_project_id
            WHERE pr.fk_user_id = $1 AND TRIM(p.name) ILIKE $2
            ORDER BY TRIM(pr.name), TRIM(p.name)
            """,
            user["id"],
            pattern,
        )

    async def _list_pipeline_ids_for_names(
        self, user_id: int, project_name: str, pipeline_name: str
    ) -> list[int]:
        rows = await self.db_conn.fetch(
            """
            SELECT p.pipeline_id AS id
            FROM "Pipeline" p
            JOIN "Project" pr ON pr.project_id = p.fk_project_id
            WHERE pr.fk_user_id = $1
              AND TRIM(pr.name) = $2
              AND TRIM(p.name)  = $3
            ORDER BY p.pipeline_id
            """,
            user_id,
            project_name,
            pipeline_name,
        )
        return [int(r["id"]) for r in rows]

    async def _fetch_graphs(
        self, user_id: int, pipeline_ids: list[int], *, include_nested: bool
    ) -> dict[int, dict[str, Any]]:
        rows = await self.db_conn.fetch(
            f"""
            WITH RECURSIVE reachable(id) AS (
                SELECT p.pipeline_id
                FROM "Pipeline" p
                JOIN "Project" pr ON pr.project_id = p.fk_project_id
                WHERE p.pipeline_id = ANY($1::int[]) AND pr.fk_user_id = $2
                -- UNION deduplicates pipeline IDs across all recursion levels.
                UNION
                SELECT child.pipeline_id
                FROM reachable r
                JOIN "Node" n ON n.fk_pipeline_id = r.id
                JOIN "Pipeline" child ON child.pipeline_id = n.fk_sub_pipeline
                JOIN "Project" owner ON owner.project_id = child.fk_project_id
                WHERE $3::boolean AND owner.fk_user_id = $2
            )
            SELECT {_PIPELINE_COLS},
                (
                    SELECT COALESCE(json_agg(nodes ORDER BY nodes.id), '[]'::json)
                    FROM (
                        SELECT {_NODE_COLS}
                        FROM "Node" n
                        {_NODE_JOINS}
                        WHERE n.fk_pipeline_id = p.pipeline_id
                    ) nodes
                ) AS nodes,
                (
                    SELECT COALESCE(json_agg(links), '[]'::json)
                    FROM (
                        SELECT
                            e.edge_id AS id,
                            e.fk_from_node AS from_node,
                            e.fk_to_node AS to_node,
                            e.source_handle,
                            e.target_handle
                        FROM "Edge" e
                        JOIN "Node" n ON n.node_id = e.fk_from_node
                        WHERE n.fk_pipeline_id = p.pipeline_id
                    ) links
                ) AS links
            FROM reachable r
            JOIN "Pipeline" p ON p.pipeline_id = r.id
            JOIN "Project" pr ON pr.project_id = p.fk_project_id
            """,
            pipeline_ids,
            user_id,
            include_nested,
        )
        return {row["id"]: self._decode_graph(row) for row in rows}

    @staticmethod
    def _decode_graph(graph) -> dict[str, Any]:
        pipeline = dict(graph)
        node_list = json.loads(pipeline.pop("nodes"))
        link_list = json.loads(pipeline.pop("links"))
        for node in node_list:
            node["node_config"] = parse_json_object(node.get("node_config"))
            node["tool_config"] = parse_json_object(node.get("tool_config"))
        return {
            "pipeline": pipeline,
            "nodes": node_list,
            "links": link_list,
            "statistics": {
                "total_nodes": len(node_list),
                "total_links": len(link_list),
            },
        }

    def _gather_nested_pipeline_specs(
        self,
        graphs: dict[int, dict[str, Any]],
        nodes: list[dict[str, Any]],
        ancestors: set[int],
    ) -> dict[str, dict[str, Any]]:
        specs = {}
        expanded_ids = set()
        for node in nodes:
            nid = node.get("nested_pipeline_id")
            if nid not in graphs or nid in ancestors or nid in expanded_ids:
                continue
            expanded_ids.add(nid)
            nested = graphs[nid]
            name = nested["pipeline"]["name"]
            inner = self._gather_nested_pipeline_specs(
                graphs, nested["nodes"], ancestors | {nid}
            )
            spec = pipeline_spec_from_graph(
                nested["pipeline"], nested["nodes"], nested["links"], nested_specs=inner
            )
            spec["_raw_nodes"] = nested["nodes"]
            spec["_raw_links"] = nested["links"]
            specs[name] = spec
            specs.update(inner)
        return specs

    async def _structure_for_user_pipeline(
        self, user: dict[str, Any], pipeline_id: int, *, include_nested: bool = False
    ) -> dict[str, Any] | None:
        graphs = await self._fetch_graphs(
            user["id"], [pipeline_id], include_nested=include_nested
        )
        body = graphs.pop(pipeline_id, None)
        if body is None:
            return None
        if include_nested:
            body["_nested_graphs"] = graphs
        return {"user": dict(user), **body}

    async def get_structure_of_pipeline(self, pipeline_id: int) -> dict[str, Any] | None:
        user = await self._authenticate()
        return await self._structure_for_user_pipeline(user, pipeline_id)

    async def load_structure_by_project_and_pipeline(
        self, project_name: str, pipeline_name: str, *, include_nested: bool = False
    ) -> dict[str, Any] | None:
        user = await self._authenticate()
        pr_name = project_name.strip()
        pl_name = pipeline_name.strip()
        if not pr_name or not pl_name:
            raise ValueError("Нужны непустые project_name и pipeline_name")

        ids = await self._list_pipeline_ids_for_names(user["id"], pr_name, pl_name)
        if not ids:
            return None
        if len(ids) > 1:
            raise ValueError(
                "Найдено несколько пайплайнов с этой парой project_name и pipeline_name; "
                "нужна уникальность в базе."
            )
        return await self._structure_for_user_pipeline(user, ids[0], include_nested=include_nested)

    async def export_structure_to_llm(self, structure: dict[str, Any]) -> dict[str, Any]:
        user = structure.get("user") or {}
        user_id = int(user["id"])
        nodes = structure["nodes"]
        links = [dict(l) for l in structure["links"]]
        graphs = structure.get("_nested_graphs")
        if graphs is None:
            child_ids = {n["nested_pipeline_id"] for n in nodes if n.get("nested_pipeline_id")}
            graphs = {}
            if child_ids:
                graphs = await self._fetch_graphs(user_id, list(child_ids), include_nested=True)
        nested_specs = self._gather_nested_pipeline_specs(
            graphs, nodes, {structure["pipeline"]["id"]}
        )
        return pipeline_spec_from_graph(
            structure["pipeline"],
            nodes,
            links,
            nested_specs=nested_specs,
        )

    async def export_pipeline_to_llm(
        self, pipeline_id: int
    ) -> Optional[Dict[str, Any]]:
        user = await self._authenticate()
        structure = await self._structure_for_user_pipeline(user, pipeline_id, include_nested=True)
        if not structure:
            return None
        return await self.export_structure_to_llm(structure)
