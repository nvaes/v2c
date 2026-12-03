from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.concurrency import run_in_threadpool

from .. import plan_auto, vsphere_bridge
from ..cache import get_cached_inventory
from ..db import get_db, get_session_factory
from ..models import Credential, Endpoint, Job, JobDisk, Plan, PlanVm, Relay, SyncRound, User
from ..schemas import (PlanAutoRequest, PlanAutoResponse, PlanCreate, PlanOut, PlanPreflightResponse, PlanTargetUpdate,
                       PlanVmMappingUpdate, SourceDisk, SourceGuest, SourceNic)
from ..security import decrypt_credential_password, require_role
from .jobs import _connection_args
from datamover import fusioncompute as fc

router = APIRouter(prefix="/api/v1/plans", tags=["plans"])


@router.post("", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
async def create_plan(body: PlanCreate, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require_role("operator"))) -> Plan:
    source = await db.get(Endpoint, body.source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="endpoint source introuvable")
    if body.target_id is not None and await db.get(Endpoint, body.target_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="endpoint cible introuvable")

    plan = Plan(name=body.name, source_id=body.source_id, target_id=body.target_id,
               created_by=user.id)
    plan.vms = [PlanVm(src_vm_moref=v.moref, src_instance_uuid=v.instance_uuid,
                       src_vm_name=v.name) for v in body.vms]
    db.add(plan)
    await db.commit()
    result = await db.execute(
        select(Plan).where(Plan.id == plan.id).options(selectinload(Plan.vms)))
    return result.scalar_one()


@router.post("/auto", response_model=PlanAutoResponse)
async def auto_plans(body: PlanAutoRequest, db: AsyncSession = Depends(get_db),
                     user: User = Depends(require_role("operator"))) -> dict:
    """
    Migration complète d'une source : découpe son dernier inventaire connu en
    plans (voir api/plan_auto.py pour les critères). `dry_run` (défaut) ne
    fait que proposer ; sinon les plans sont créés, sans cible.
    """
    source = await db.get(Endpoint, body.source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="endpoint source introuvable")
    inventory = await get_cached_inventory(body.source_id)
    if inventory is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"aucun inventaire connu pour {source.name} — ouvrir "
                                   "« Voir les VM » de cet environnement d'abord")
    planned = set((await db.execute(
        select(PlanVm.src_instance_uuid).join(Plan).where(Plan.source_id == body.source_id)
    )).scalars())
    result = plan_auto.generate(inventory, planned, prefix=body.prefix or source.name,
                                max_disks=body.max_disks, max_capacity_gb=body.max_capacity_gb,
                                max_vms=body.max_vms, pilot_size=body.pilot_size,
                                group_by=tuple(body.group_by))
    result["created"] = []
    if not body.dry_run:
        for p in result["plans"]:
            plan = Plan(name=p["name"], source_id=body.source_id, created_by=user.id)
            plan.vms = [PlanVm(src_vm_moref=v["moref"], src_instance_uuid=v["instance_uuid"],
                               src_vm_name=v["name"]) for v in p["vms"]]
            db.add(plan)
            await db.flush()
            result["created"].append(plan.id)
        await db.commit()
    return result


@router.get("", response_model=list[PlanOut])
async def list_plans(db: AsyncSession = Depends(get_db),
                     _user: User = Depends(require_role("viewer"))) -> list[Plan]:
    result = await db.execute(select(Plan).options(selectinload(Plan.vms)).order_by(Plan.created_at.desc()))
    return list(result.scalars())


@router.get("/{plan_id}", response_model=PlanOut)
async def get_plan(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                   _user: User = Depends(require_role("viewer"))) -> Plan:
    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")
    return plan


@router.get("/{plan_id}/preflight", response_model=PlanPreflightResponse)
async def plan_preflight(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                         _user: User = Depends(require_role("viewer"))) -> dict:
    """
    Repasse chaque VM du plan par datamover.preflight.run_preflight, à la
    demande — les VM peuvent avoir changé d'état depuis la création du plan
    (CBT désactivé entretemps, VM éteinte, etc.), donc pas de simple lecture
    de ce qui a été mis en cache à la sélection.
    """
    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")

    endpoint = await db.get(Endpoint, plan.source_id)
    cred = await db.get(Credential, endpoint.credential_id)
    args = {"host": endpoint.url, "user": cred.username,
           "password": decrypt_credential_password(cred),
           "port": 443, "verify_tls": endpoint.verify_tls,
           "instance_uuids": [v.src_instance_uuid for v in plan.vms]}
    try:
        vms = await run_in_threadpool(vsphere_bridge.preflight_many, **args)
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"connexion à {endpoint.name} impossible : {exc}") from exc
    return {"plan_id": plan_id, "vms": vms}


@router.get("/{plan_id}/source-nics", response_model=dict[str, list[SourceNic]])
async def plan_source_nics(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                           _user: User = Depends(require_role("viewer"))) -> dict:
    """Cartes réseau actuelles de chaque VM du plan, lues sur le vCenter/ESXi
    source, par id de VM de plan — base du mapping réseau carte par carte."""
    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")

    endpoint = await db.get(Endpoint, plan.source_id)
    cred = await db.get(Credential, endpoint.credential_id)
    try:
        by_uuid = await run_in_threadpool(
            vsphere_bridge.nics_many, host=endpoint.url, user=cred.username,
            password=decrypt_credential_password(cred), port=endpoint.port or 443,
            verify_tls=endpoint.verify_tls,
            instance_uuids=[v.src_instance_uuid for v in plan.vms])
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"connexion à {endpoint.name} impossible : {exc}") from exc
    return {str(v.id): by_uuid.get(v.src_instance_uuid, []) for v in plan.vms}


@router.get("/{plan_id}/source-disks", response_model=dict[str, list[SourceDisk]])
async def plan_source_disks(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                            _user: User = Depends(require_role("viewer"))) -> dict:
    """Disques actuels de chaque VM du plan, lus sur le vCenter/ESXi source,
    par id de VM de plan — base du choix du datastore disque par disque."""
    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")

    endpoint = await db.get(Endpoint, plan.source_id)
    cred = await db.get(Credential, endpoint.credential_id)
    try:
        by_uuid = await run_in_threadpool(
            vsphere_bridge.disks_many, host=endpoint.url, user=cred.username,
            password=decrypt_credential_password(cred), port=endpoint.port or 443,
            verify_tls=endpoint.verify_tls,
            instance_uuids=[v.src_instance_uuid for v in plan.vms])
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"connexion à {endpoint.name} impossible : {exc}") from exc
    return {str(v.id): by_uuid.get(v.src_instance_uuid, []) for v in plan.vms}


@router.get("/{plan_id}/source-guests", response_model=dict[str, SourceGuest])
async def plan_source_guests(plan_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                             _user: User = Depends(require_role("viewer"))) -> dict:
    """OS invité de chaque VM du plan, lu sur le vCenter/ESXi source, par id
    de VM de plan — l'interface prévient avant de migrer une VM Windows
    (pilotes virtio à installer dans la VM source, rien n'est injecté)."""
    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")

    endpoint = await db.get(Endpoint, plan.source_id)
    cred = await db.get(Credential, endpoint.credential_id)
    try:
        by_uuid = await run_in_threadpool(
            vsphere_bridge.guests_many, host=endpoint.url, user=cred.username,
            password=decrypt_credential_password(cred), port=endpoint.port or 443,
            verify_tls=endpoint.verify_tls,
            instance_uuids=[v.src_instance_uuid for v in plan.vms])
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"connexion à {endpoint.name} impossible : {exc}") from exc
    return {str(v.id): by_uuid[v.src_instance_uuid] for v in plan.vms
            if v.src_instance_uuid in by_uuid}


@router.put("/{plan_id}/target", response_model=PlanOut)
async def set_plan_target(plan_id: uuid.UUID, body: PlanTargetUpdate,
                          db: AsyncSession = Depends(get_db),
                          _user: User = Depends(require_role("operator"))) -> Plan:
    """
    Choix de l'environnement FusionCompute cible d'un plan (étape 3 du flux
    voulu, 17/09/2026) — séparé de la création du plan : le plan
    existe déjà (créé depuis l'inventaire source) avant qu'une cible ne soit
    choisie, donc c'est une mise à jour, pas un champ de PlanCreate.
    """
    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")

    target = await db.get(Endpoint, body.target_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="endpoint cible introuvable")
    if target.kind != "fusioncompute":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="la cible d'un plan doit être un endpoint FusionCompute")

    plan.target_id = body.target_id
    await db.commit()
    await db.refresh(plan)
    return plan


@router.put("/{plan_id}/vms/{plan_vm_id}/mapping", response_model=PlanOut)
async def set_plan_vm_mapping(plan_id: uuid.UUID, plan_vm_id: uuid.UUID,
                              body: PlanVmMappingUpdate,
                              db: AsyncSession = Depends(get_db),
                              _user: User = Depends(require_role("operator"))) -> Plan:
    """
    Mapping datastore/réseau cible d'une VM du plan (étapes 4-5) : ne fait
    que recopier ce que /endpoints/{target}/datastores et /networks ont
    renvoyé, l'API ne valide pas ici que l'urn existe encore côté
    FusionCompute (ça se refera à l'exécution du job, L2 — pas la peine de
    reconnecter au VRM juste pour enregistrer un choix).
    """
    plan_vm = await db.get(PlanVm, plan_vm_id)
    if plan_vm is None or plan_vm.plan_id != plan_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="VM de plan introuvable")

    if body.datastore_urn is not None:
        plan_vm.tgt_datastore_urn = body.datastore_urn
        plan_vm.tgt_datastore_name = body.datastore_name
    if body.network_urn is not None:
        plan_vm.tgt_network_urn = body.network_urn
        plan_vm.tgt_network_name = body.network_name
    if body.nics is not None:
        nics = sorted(body.nics, key=lambda n: n.device_key)
        plan_vm.nic_mappings = [n.model_dump() for n in nics]
        first = next((n for n in nics if n.tgt_network_urn), None)
        plan_vm.tgt_network_urn = first.tgt_network_urn if first else None
        plan_vm.tgt_network_name = first.tgt_network_name if first else None
    if body.disks is not None:
        plan_vm.disk_mappings = [d.model_dump()
                                 for d in sorted(body.disks, key=lambda d: d.device_key)]
    await db.commit()

    result = await db.execute(
        select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.vms)))
    return result.scalar_one()


@router.delete("/{plan_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_plan(plan_id: uuid.UUID, with_jobs: bool = False, delete_volumes: bool = True,
                      stream: bool = False,
                      db: AsyncSession = Depends(get_db),
                      _user: User = Depends(require_role("operator"))) -> Response | None:
    """
    Supprime un plan et ses VM (cascade `plan_vms.plan_id`).

    Sans `with_jobs`, refuse (409) si des jobs référencent le plan :
    `jobs.plan_id` n'a volontairement pas de `ON DELETE CASCADE` (§8.1), pour
    ne jamais perdre un historique d'exécution en silence.

    Avec `with_jobs=true` (bouton « Supprimer » de la page Plans, 26/10/2026) :
    supprime aussi les jobs et leur historique, sauf si l'un d'eux est en
    pleine copie ou bascule (409 : attendre la fin, ou faire un rollback).
    `delete_volumes` (défaut oui) détache du relais et supprime sur
    FusionCompute les volumes des migrations non terminées — copies
    partielles qui occuperaient sinon des emplacements disque du relais.
    Les volumes d'une migration terminée (CUTOVER_DONE) appartiennent à la
    VM migrée : jamais touchés. Idem dès que la VM cible a été créée
    (`tgt_vm_uri`), même après un rollback (03/11/2026) : les volumes y sont
    attachés et la VM cible n'est jamais supprimée par l'application.

    Avec `stream=true` (27/10/2026) : après les vérifications (erreurs HTTP
    habituelles), répond 200 en NDJSON — une ligne `{"t","level","msg"}` par
    étape, puis `{"done": true}` ou `{"error": "..."}` — pour le popup de
    suppression de la page Plans. La suppression tourne dans une tâche à
    part : fermer le popup ou la page ne l'interrompt pas.
    """
    # VM chargées d'avance : la cascade ORM Plan.vms ne peut pas les charger
    # paresseusement en asynchrone au moment du delete.
    plan = (await db.execute(select(Plan).where(Plan.id == plan_id)
                             .options(selectinload(Plan.vms)))).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="plan introuvable")

    jobs = (await db.execute(select(Job).where(Job.plan_id == plan_id))).scalars().all()
    if jobs and not with_jobs:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"ce plan est encore référencé par {len(jobs)} job(s) d'exécution — "
                   f"les supprimer avec le plan (with_jobs=true) ou les supprimer d'abord")

    running = {r.job_id for r in (await db.execute(
        select(SyncRound).where(SyncRound.job_id.in_([j.id for j in jobs]),
                                SyncRound.status == "running"))).scalars()}
    busy = [j for j in jobs if j.id in running or j.state in _BUSY_STATES]
    if busy:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="copie ou bascule en cours pour "
                   + ", ".join(f"{j.src_vm_name} ({j.state})" for j in busy)
                   + " — attendre la fin du round ou faire un rollback avant de supprimer")

    if not stream:
        try:
            await _delete_plan_work(db, plan, jobs, delete_volumes, lambda level, msg: None)
        except fc.FusionComputeError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
        return None

    # La session de la dépendance est fermée avant l'envoi du corps
    # (FastAPI >= 0.106) : la tâche ouvre la sienne.
    plan_name, job_ids = plan.name, [j.id for j in jobs]
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict] = asyncio.Queue()

    def log(level: str, msg: str) -> None:
        # Appelé aussi depuis le thread des appels FusionCompute.
        line = {"t": datetime.now(timezone.utc).isoformat(), "level": level, "msg": msg}
        loop.call_soon_threadsafe(queue.put_nowait, line)

    async def work() -> None:
        try:
            async with get_session_factory()() as session:
                p = (await session.execute(select(Plan).where(Plan.id == plan_id)
                                           .options(selectinload(Plan.vms)))).scalar_one()
                js = (await session.execute(select(Job).where(Job.id.in_(job_ids)))).scalars().all()
                await _delete_plan_work(session, p, js, delete_volumes, log)
            loop.call_soon_threadsafe(queue.put_nowait, {"done": True})
        except Exception as exc:  # noqa: BLE001 — rapporté dans le popup
            log("error", str(exc))
            loop.call_soon_threadsafe(queue.put_nowait, {"error": str(exc)})

    task = asyncio.create_task(work())
    _DELETE_TASKS.add(task)
    task.add_done_callback(_DELETE_TASKS.discard)
    log("info", f"suppression du plan « {plan_name} » : {len(job_ids)} job(s)")

    async def body():
        while True:
            line = await queue.get()
            yield json.dumps(line, ensure_ascii=False) + "\n"
            if "done" in line or "error" in line:
                return

    return StreamingResponse(body(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Références fortes sur les suppressions en cours (sinon le GC peut
# collecter une tâche asyncio dont plus personne n'attend le résultat).
_DELETE_TASKS: set[asyncio.Task] = set()


async def _delete_plan_work(db: AsyncSession, plan: Plan, jobs: list[Job], delete_volumes: bool,
                            log: Callable[[str, str], None]) -> None:
    """Volumes FusionCompute, jobs puis plan. Un échec FusionCompute laisse
    jobs et plan intacts côté application (rien n'est commité)."""
    if delete_volumes:
        for job in jobs:
            if job.state == "CUTOVER_DONE":
                log("info", f"{job.src_vm_name} : migration terminée, volumes conservés")
                continue
            if job.tgt_vm_uri:
                log("info", f"{job.src_vm_name} : VM cible créée sur FusionCompute "
                            f"({job.state}), volumes conservés avec elle")
                continue
            try:
                await _release_volumes(db, job, log)
            except fc.FusionComputeError as exc:
                raise fc.FusionComputeError(
                    f"suppression des volumes de {job.src_vm_name} sur FusionCompute "
                    f"impossible : {exc} — rien n'a été supprimé côté application") from exc

    for job in jobs:
        await db.delete(job)
        log("info", f"{job.src_vm_name} : job et historique supprimés")
    await db.flush()
    await db.delete(plan)
    await db.commit()
    log("info", f"plan « {plan.name} » supprimé")


# Copie ou bascule en cours : un job dans ces états ne se supprime pas.
_BUSY_STATES = {"PROVISIONING", "CUTOVER_PENDING", "QUIESCING", "FINAL_DELTA",
                "FINALIZING", "ROLLBACK"}


async def _release_volumes(db: AsyncSession, job: Job,
                           log: Callable[[str, str], None] = lambda level, msg: None) -> None:
    """Détache du relais puis supprime les volumes FusionCompute d'un job."""
    disks = [d for d in (await db.execute(
        select(JobDisk).where(JobDisk.job_id == job.id))).scalars() if d.tgt_volume_uri]
    if not disks:
        log("info", f"{job.src_vm_name} : aucun volume FusionCompute à supprimer")
        return
    target = await db.get(Endpoint, job.target_id)
    args = await _connection_args(db, target)
    relay = await db.get(Relay, job.relay_id) if job.relay_id else None
    name = job.src_vm_name

    def _release() -> None:
        log("info", f"{name} : connexion au VRM {args['host']}")
        with fc.FusionComputeClient(args["host"], args["user"], args["password"],
                                    port=target.port or fc.DEFAULT_API_PORT,
                                    verify=target.verify_tls) as client:
            relay_vm_id = relay.fc_vm_uri.rstrip("/").rsplit("/", 1)[-1] if relay else None
            on_relay = ({d["volumeUrn"] for d in client.get_vm(relay_vm_id)["vmConfig"]["disks"]}
                        if relay_vm_id else set())
            for i, d in enumerate(disks, 1):
                vol_id = d.tgt_volume_uri.rstrip("/").rsplit("/", 1)[-1]
                urn = f"urn:sites:{client.site.id}:volumes:{vol_id}"
                label = f"{name} : volume {i}/{len(disks)} ({vol_id}, {d.capacity_bytes / 2**30:.0f} Gio)"
                try:
                    client.get_volume(vol_id)
                except fc.FusionComputeError:
                    log("info", f"{label} déjà supprimé")
                    continue
                if urn in on_relay:
                    log("info", f"{label} : détachement du relais…")
                    client.wait_task(client.detach_volume(relay_vm_id, vol_urn=urn)["taskUri"])
                log("info", f"{label} : suppression…")
                task = client.delete_volume(vol_id).get("taskUri")
                if task:
                    client.wait_task(task)
                log("info", f"{label} supprimé")

    await run_in_threadpool(_release)

