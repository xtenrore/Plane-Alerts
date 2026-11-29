#!/usr/bin/env python3
"""Resolve and optionally provision the single Plane Alerts Railway target.

Supports Account tokens, Workspace tokens (`Authorization: Bearer`), and
Project tokens (`Project-Access-Token`) without ever printing secret values.
Never provisions or touches retired AI-Ops services — only the main Plane Alerts
Telegram bot + persistent `/data/prediction_lab` volume service.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any
import urllib.error
import urllib.request

GRAPHQL_URL = "https://backboard.railway.com/graphql/v2"
PREFERRED_PROJECT_ID = "9ac53449-aaa8-4076-b836-6458aceff169"
PREFERRED_ENVIRONMENT_ID = "04f8c510-2ac1-4691-8d5e-594597e1bc74"
PREFERRED_SERVICE_ID = "e3f7819f-ad54-4c1a-b298-7a2663f22276"
EXCLUDED_SERVICE_KEYWORDS = ("ai-ops", "ai_ops", "aiops", "postgres", "mongo", "redis", "mysql")


def _gql(token: str, auth_mode: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "plane-alerts-ci/6.0.1",
    }
    if auth_mode == "project":
        headers["Project-Access-Token"] = token
    else:
        headers["Authorization"] = f"Bearer {token}"

    body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(GRAPHQL_URL, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="ignore")[:240]
        except Exception:
            pass
        raise RuntimeError(f"Railway GraphQL HTTP {exc.code}: {detail}") from None
    except Exception as exc:
        raise RuntimeError(f"Railway GraphQL transport error: {type(exc).__name__}") from None

    if payload.get("errors"):
        msgs = "; ".join(str(e.get("message") or "error") for e in payload["errors"])
        raise RuntimeError(f"Railway GraphQL error: {msgs}")
    return payload.get("data") or {}


def _candidate_tokens() -> list[str]:
    seen: list[str] = []
    for name in ("RAILWAY_API_TOKEN", "RAILWAY_TOKEN"):
        val = (os.environ.get(name) or "").strip()
        if val and val not in seen:
            seen.append(val)
    return seen


def _is_excluded_service(name: str) -> bool:
    lowered = (name or "").strip().lower()
    return any(tok in lowered for tok in EXCLUDED_SERVICE_KEYWORDS)


def resolve_target(*, provision: bool = False) -> dict[str, str]:
    tokens = _candidate_tokens()
    if not tokens:
        raise SystemExit("error: Missing RAILWAY_API_TOKEN / RAILWAY_TOKEN secret.")

    last_err = "no valid token mode matched"
    for tok in tokens:
        # 1. Try Bearer (Account / Workspace API token)
        try:
            data = _gql(
                tok,
                "api",
                """
                query {
                  projects {
                    edges {
                      node {
                        id
                        name
                        environments { edges { node { id name } } }
                        services { edges { node { id name } } }
                      }
                    }
                  }
                }
                """,
            )
            projects = [edge["node"] for edge in ((data.get("projects") or {}).get("edges") or []) if edge.get("node")]
            proj = None
            for p in projects:
                if p.get("id") == PREFERRED_PROJECT_ID:
                    proj = p
                    break
            if proj is None:
                non_ai_projects = [
                    p for p in projects if "ai-ops" not in (p.get("name") or "").lower() and "ai_ops" not in (p.get("name") or "").lower()
                ]
                for p in non_ai_projects:
                    pname = (p.get("name") or "").lower()
                    if "plane" in pname or "alert" in pname:
                        proj = p
                        break
                if proj is None and non_ai_projects:
                    proj = non_ai_projects[0]

            if proj is None:
                if not provision:
                    raise RuntimeError("No accessible Railway projects found for Bearer token.")
                workspace_id = None
                try:
                    me_data = _gql(tok, "api", "query { me { workspaces { id name } } }")
                    workspaces = ((me_data.get("me") or {}).get("workspaces")) or []
                    if workspaces:
                        workspace_id = workspaces[0].get("id")
                except Exception:
                    workspace_id = None
                create_input: dict[str, Any] = {"name": "plane-alerts"}
                if workspace_id:
                    create_input["workspaceId"] = workspace_id
                created = _gql(
                    tok,
                    "api",
                    """
                    mutation($input: ProjectCreateInput!) {
                      projectCreate(input: $input) {
                        id
                        name
                        environments { edges { node { id name } } }
                        services { edges { node { id name } } }
                      }
                    }
                    """,
                    {"input": create_input},
                )
                proj = created["projectCreate"]

            project_id = str(proj["id"])
            envs = [e["node"] for e in ((proj.get("environments") or {}).get("edges") or []) if e.get("node")]
            env_node = next((e for e in envs if e.get("id") == PREFERRED_ENVIRONMENT_ID), None)
            if env_node is None:
                env_node = next((e for e in envs if (e.get("name") or "").lower() == "production"), None)
            if env_node is None and envs:
                env_node = envs[0]
            if env_node is None:
                raise RuntimeError(f"Project {project_id} has no environments.")
            environment_id = str(env_node["id"])

            svcs = [s["node"] for s in ((proj.get("services") or {}).get("edges") or []) if s.get("node")]
            svc_node = next((s for s in svcs if s.get("id") == PREFERRED_SERVICE_ID), None)
            if svc_node is None:
                candidates = [s for s in svcs if not _is_excluded_service(str(s.get("name") or ""))]
                svc_node = next(
                    (s for s in candidates if "plane" in (s.get("name") or "").lower() or "bot" in (s.get("name") or "").lower()),
                    candidates[0] if candidates else None,
                )
            if svc_node is None:
                if not provision:
                    raise RuntimeError(f"Project {project_id} has no Plane Alerts service yet.")
                created_svc = _gql(
                    tok,
                    "api",
                    """
                    mutation($input: ServiceCreateInput!) {
                      serviceCreate(input: $input) { id name }
                    }
                    """,
                    {"input": {"projectId": project_id, "name": "plane-alerts"}},
                )
                svc_node = created_svc["serviceCreate"]

            service_id = str(svc_node["id"])
            if provision:
                _ensure_service_domain_and_volume(tok, "api", project_id, environment_id, service_id)
            return {
                "auth_mode": "api",
                "token": tok,
                "project_id": project_id,
                "environment_id": environment_id,
                "service_id": service_id,
            }
        except Exception as api_exc:
            last_err = str(api_exc)

        # 2. Try Project-Access-Token (Project-scoped token)
        try:
            pt = _gql(tok, "project", "query { projectToken { projectId environmentId } }").get("projectToken") or {}
            project_id = str(pt.get("projectId") or "").strip()
            environment_id = str(pt.get("environmentId") or "").strip()
            if not project_id or not environment_id:
                raise RuntimeError("projectToken returned empty projectId/environmentId")
            pdata = _gql(
                tok,
                "project",
                """
                query($id: String!) {
                  project(id: $id) {
                    id
                    name
                    services { edges { node { id name } } }
                  }
                }
                """,
                {"id": project_id},
            ).get("project") or {}
            svcs = [s["node"] for s in ((pdata.get("services") or {}).get("edges") or []) if s.get("node")]
            svc_node = next((s for s in svcs if s.get("id") == PREFERRED_SERVICE_ID), None)
            if svc_node is None:
                candidates = [s for s in svcs if not _is_excluded_service(str(s.get("name") or ""))]
                svc_node = next(
                    (s for s in candidates if "plane" in (s.get("name") or "").lower() or "bot" in (s.get("name") or "").lower()),
                    candidates[0] if candidates else None,
                )
            if svc_node is None:
                if not provision:
                    raise RuntimeError(f"Project {project_id} has no Plane Alerts service yet.")
                created_svc = _gql(
                    tok,
                    "project",
                    """
                    mutation($input: ServiceCreateInput!) {
                      serviceCreate(input: $input) { id name }
                    }
                    """,
                    {"input": {"projectId": project_id, "name": "plane-alerts"}},
                )
                svc_node = created_svc["serviceCreate"]
            service_id = str(svc_node["id"])
            if provision:
                _ensure_service_domain_and_volume(tok, "project", project_id, environment_id, service_id)
            return {
                "auth_mode": "project",
                "token": tok,
                "project_id": project_id,
                "environment_id": environment_id,
                "service_id": service_id,
            }
        except Exception as proj_exc:
            last_err = f"{last_err} | project-mode: {proj_exc}"

    raise SystemExit(f"error: Railway authentication/discovery failed ({last_err})")


def _ensure_service_domain_and_volume(
    token: str,
    auth_mode: str,
    project_id: str,
    environment_id: str,
    service_id: str,
) -> None:
    # Ensure a *.up.railway.app public service domain exists so RAILWAY_PUBLIC_DOMAIN is populated
    try:
        doms = _gql(
            token,
            auth_mode,
            """
            query($projectId: String!, $environmentId: String!, $serviceId: String!) {
              domains(projectId: $projectId, environmentId: $environmentId, serviceId: $serviceId) {
                serviceDomains { domain }
                customDomains { domain }
              }
            }
            """,
            {"projectId": project_id, "environmentId": environment_id, "serviceId": service_id},
        ).get("domains") or {}
        existing = (doms.get("serviceDomains") or []) + (doms.get("customDomains") or [])
        if not existing:
            _gql(
                token,
                auth_mode,
                """
                mutation($input: ServiceDomainCreateInput!) {
                  serviceDomainCreate(input: $input) { domain }
                }
                """,
                {"input": {"environmentId": environment_id, "serviceId": service_id}},
            )
            print("Provisioned public Railway service domain for Plane Alerts.")
    except Exception as exc:
        print(f"note: domain check/create skipped ({exc})")

    # Ensure persistent /data/prediction_lab volume exists on the service
    try:
        pdata = _gql(
            token,
            auth_mode,
            """
            query($id: String!) {
              project(id: $id) {
                volumes {
                  edges {
                    node {
                      id
                      volumeInstances {
                        edges {
                          node {
                            serviceId
                            environmentId
                            mountPath
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
            """,
            {"id": project_id},
        ).get("project") or {}
        has_volume = False
        for vedge in ((pdata.get("volumes") or {}).get("edges") or []):
            vnode = vedge.get("node") or {}
            for iedge in ((vnode.get("volumeInstances") or {}).get("edges") or []):
                inode = iedge.get("node") or {}
                if (
                    inode.get("serviceId") == service_id
                    and inode.get("environmentId") == environment_id
                    and inode.get("mountPath") == "/data/prediction_lab"
                ):
                    has_volume = True
                    break
        if not has_volume:
            _gql(
                token,
                auth_mode,
                """
                mutation($input: VolumeCreateInput!) {
                  volumeCreate(input: $input) { id }
                }
                """,
                {
                    "input": {
                        "projectId": project_id,
                        "environmentId": environment_id,
                        "serviceId": service_id,
                        "mountPath": "/data/prediction_lab",
                    }
                },
            )
            print("Provisioned persistent /data/prediction_lab volume on Plane Alerts service.")
    except Exception as exc:
        print(f"note: GraphQL volume check/create skipped ({exc})")


def upsert_variables(
    target: dict[str, str],
    var_names: list[str],
    *,
    delete_names: list[str] | None = None,
    skip_deploys: bool = True,
) -> None:
    missing = [name for name in var_names if not (os.environ.get(name) or "").strip()]
    if missing:
        raise SystemExit("error: refusing partial sync; missing allowlisted secret(s): " + " ".join(missing))

    variables = {name: os.environ[name] for name in var_names}
    variables["DATABASE_BACKEND"] = "sqlite"
    variables["SQLITE_PATH"] = "/data/prediction_lab/runtime/planealerts.db"
    variables["PREDICTION_LAB_ROOT"] = "/data/prediction_lab"
    variables["PLANE_DIAGNOSTICS_V6_ENABLED"] = "true"

    _gql(
        target["token"],
        target["auth_mode"],
        """
        mutation($input: VariableCollectionUpsertInput!) {
          variableCollectionUpsert(input: $input)
        }
        """,
        {
            "input": {
                "projectId": target["project_id"],
                "environmentId": target["environment_id"],
                "serviceId": target["service_id"],
                "variables": variables,
                "skipDeploys": skip_deploys,
            }
        },
    )

    for obsolete in delete_names or []:
        try:
            _gql(
                target["token"],
                target["auth_mode"],
                """
                mutation($input: VariableDeleteInput!) {
                  variableDelete(input: $input)
                }
                """,
                {
                    "input": {
                        "projectId": target["project_id"],
                        "environmentId": target["environment_id"],
                        "serviceId": target["service_id"],
                        "name": obsolete,
                    }
                },
            )
        except Exception:
            pass

    remote_vars = fetch_variables(target)
    expected = set(variables.keys())
    absent = sorted(expected - set(remote_vars.keys()))
    if absent:
        raise SystemExit("error: Railway variable verification failed for: " + ", ".join(absent))
    print(f"Verified {len(expected)} Railway variables on service {target['service_id']}; no secret values printed.")


def fetch_variables(target: dict[str, str]) -> dict[str, str]:
    data = _gql(
        target["token"],
        target["auth_mode"],
        """
        query($projectId: String!, $environmentId: String!, $serviceId: String!) {
          variables(projectId: $projectId, environmentId: $environmentId, serviceId: $serviceId)
        }
        """,
        {
            "projectId": target["project_id"],
            "environmentId": target["environment_id"],
            "serviceId": target["service_id"],
        },
    )
    raw = data.get("variables")
    return raw if isinstance(raw, dict) else {}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provision", action="store_true", help="Create project/service/domain/volume if absent")
    parser.add_argument("--write-github-env", action="store_true", help="Export resolved IDs and auth mode to GITHUB_ENV")
    parser.add_argument("--write-github-output", action="store_true", help="Write non-secret target IDs to GITHUB_OUTPUT")
    parser.add_argument("--upsert-vars", nargs="*", default=None, help="Sync named env vars to Railway via GraphQL")
    parser.add_argument("--delete-vars", nargs="*", default=None, help="Remove retired variable names if present")
    parser.add_argument("--dump-vars-json", default="", help="Write service variables JSON to restricted local file")
    args = parser.parse_args()

    target = resolve_target(provision=args.provision)
    print(
        f"Resolved Plane Alerts Railway target: project={target['project_id']} "
        f"environment={target['environment_id']} service={target['service_id']} auth_mode={target['auth_mode']}"
    )

    if args.write_github_env and os.environ.get("GITHUB_ENV"):
        lines = [
            f"PROJECT_ID={target['project_id']}",
            f"ENVIRONMENT_ID={target['environment_id']}",
            f"MAIN_SERVICE_ID={target['service_id']}",
            f"RAILWAY_SERVICE_ID={target['service_id']}",
            f"RAILWAY_ENVIRONMENT_ID={target['environment_id']}",
            f"RAILWAY_AUTH_MODE={target['auth_mode']}",
        ]
        if target["auth_mode"] == "project":
            lines.append(f"RAILWAY_TOKEN={target['token']}")
            lines.append("RAILWAY_API_TOKEN=")
        else:
            lines.append(f"RAILWAY_API_TOKEN={target['token']}")
            lines.append("RAILWAY_TOKEN=")
        with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    if args.write_github_output and os.environ.get("GITHUB_OUTPUT"):
        out_lines = [
            f"project_id={target['project_id']}",
            f"environment_id={target['environment_id']}",
            f"service_id={target['service_id']}",
            f"auth_mode={target['auth_mode']}",
        ]
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as fh:
            fh.write("\n".join(out_lines) + "\n")

    if args.upsert_vars is not None:
        upsert_variables(target, list(args.upsert_vars), delete_names=list(args.delete_vars or []))

    if args.dump_vars_json:
        dest = Path(args.dump_vars_json)
        dest.write_text(json.dumps(fetch_variables(target)), encoding="utf-8")
        os.chmod(dest, 0o600)


if __name__ == "__main__":
    main()
