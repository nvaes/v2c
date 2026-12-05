"""
Jobs de migration — machine à états (ARCHITECTURE.md §5) et exécution.

- Provisioning (`POST /jobs/{id}/provision`) : vérifie l'espace du datastore
  et les emplacements du relais, puis crée et attache un volume
  FusionCompute par disque source à la VM relais.
- Rounds (seed, delta, delta final) : exécutés par `tools/v2fc_source.py
  job-run`, lancé automatiquement par le service runner
  (`tools/v2fc_runner.py`, `api/routers/runner.py`) ; job-run obtient son
  contexte ici (`run-context`) et rapporte avancement et résultat. Seul le
  runner reçoit les identifiants source (§13).
- Deltas : sur demande ou chaque jour à heure fixe, jamais périodiques.
- Bascule (`cutover`) puis finalisation : arrêt de la source, delta final,
  création de la VM cible et rattachement des volumes ; reprenable.
- Sans relais (mode validation), aucun volume n'est créé et la page
  Migration affiche la commande job-run à lancer à la main.
"""
from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from .. import vsphere_bridge
from ..db import get_db
from ..models import (Credential, DiskRound, Endpoint, Job, JobDisk, JobLogEntry,
                      Plan, PlanVm, Relay, SyncRound, User)
from ..schemas import (JobCreate, JobCutoverRequest, JobDeltaSchedule, JobLogsIn,
                       JobLogsOut, JobOut, JobRoundProgress, JobRoundReport,
                       JobRoundStart, JobRunContext)
from ..security import decrypt_credential_password, require_role
from datamover import fusioncompute as fc
from datamover.vsphere import VSphereClient, VSphereError
from relay.writer import VolumeWriter

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

# ---------------------------------------------------------------------------
# Machine à états (ARCHITECTURE.md §5) — quels états acceptent quelle action.
# ---------------------------------------------------------------------------
_PROVISIONABLE = {"CREATED", "VALIDATING"}
_SEED_STATES = {"SEEDING"}
# SYNCING : reprise d'un delta interrompu (le round « running » est réutilisé).
_DELTA_STATES = {"SYNCED", "SYNCING"}
_FINAL_STATES = {"FINAL_DELTA"}
_CUTOVER_FROM = {"SYNCED"}
# ROLLBACK : reprise d'un rollback interrompu par une erreur.
_ROLLBACK_FROM = {"CUTOVER_PENDING", "QUIESCING", "FINAL_DELTA", "FINALIZING", "CUTOVER_DONE",
                  "ROLLBACK"}


async def _load_job_full(db: AsyncSession, job_id: uuid.UUID) -> dict:
    """Renvoie le job avec ses disques et rounds pour JobOut (pas de relationship ORM déclarée sur Job -> disks/rounds dans models.py : jointure manuelle)."""
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    disks = (await db.execute(select(JobDisk).where(JobDisk.job_id == job_id))).scalars().all()
    rounds = (await db.execute(
        select(SyncRound).where(SyncRound.job_id == job_id).order_by(SyncRound.round_no))
    ).scalars().all()
    out = {c.name: getattr(job, c.name) for c in Job.__table__.columns}
    out["disks"] = disks
    out["rounds"] = rounds
    return out


async def _log(db: AsyncSession, job_id: uuid.UUID, message: str, level: str = "info") -> None:
    db.add(JobLogEntry(job_id=job_id, level=level, message=message))


async def _connection_args(db: AsyncSession, endpoint: Endpoint) -> dict:
    cred = await db.get(Credential, endpoint.credential_id)
    if cred is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="identifiants de l'endpoint introuvables")
    return {"host": endpoint.url, "user": cred.username,
           "password": decrypt_credential_password(cred),
           "port": endpoint.port, "verify_tls": endpoint.verify_tls}


def _set_state(job: Job, new_state: str) -> None:
    job.state = new_state
    # jobs.state_since est un TIMESTAMP WITHOUT TIME ZONE (Job.state_since
    # ne déclare pas timezone=True) — même piège déjà rencontré et corrigé
    # sur endpoints.last_probe_at (api/routers/endpoints.py) : asyncpg
    # refuse un datetime tz-aware sur une colonne naive ("can't subtract
    # offset-naive and offset-aware datetimes"), 500 sur toute transition
    # d'état (confirmé le 17/09/2026 sur POST .../provision).
    job.state_since = datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
@router.post("", response_model=JobOut, status_code=status.HTTP_201_CREATED)
async def create_job(body: JobCreate, db: AsyncSession = Depends(get_db),
                     user: User = Depends(require_role("operator"))) -> dict:
    plan_vm = await db.get(PlanVm, body.plan_vm_id)
    if plan_vm is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="VM de plan introuvable")
    plan = await db.get(Plan, plan_vm.plan_id)
    if plan.target_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="le plan n'a pas encore de cible FusionCompute (PUT /plans/{id}/target)")
    if not plan_vm.tgt_datastore_urn or not plan_vm.tgt_network_urn:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="cette VM du plan n'a pas encore de datastore/réseau cible "
                                   "(PUT /plans/{id}/vms/{vm_id}/mapping)")
    if body.relay_id is not None:
        relay = await db.get(Relay, body.relay_id)
        if relay is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="relais introuvable")
        # Le relais reçoit les volumes cibles en SCSI (§7.1) : il doit vivre
        # sur le même endpoint FusionCompute que la cible du plan.
        if relay.target_id != plan.target_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="ce relais n'appartient pas à l'endpoint FusionCompute cible du plan")

    job = Job(plan_id=plan.id, source_id=plan.source_id, target_id=plan.target_id,
             relay_id=body.relay_id, src_vm_moref=plan_vm.src_vm_moref,
             src_vm_name=plan_vm.src_vm_name, src_instance_uuid=plan_vm.src_instance_uuid,
             state="CREATED", created_by=user.id)
    db.add(job)
    await db.flush()
    await _log(db, job.id, f"job créé pour {job.src_vm_name} depuis le plan « {plan.name} »")
    await db.commit()
    return await _load_job_full(db, job.id)


@router.get("", response_model=list[JobOut])
async def list_jobs(db: AsyncSession = Depends(get_db),
                    _user: User = Depends(require_role("viewer"))) -> list[dict]:
    result = await db.execute(select(Job.id).order_by(Job.created_at.desc()))
    return [await _load_job_full(db, jid) for (jid,) in result.all()]


@router.get("/{job_id}", response_model=JobOut)
async def get_job(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                  _user: User = Depends(require_role("viewer"))) -> dict:
    return await _load_job_full(db, job_id)


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_job(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                     _user: User = Depends(require_role("operator"))) -> None:
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if job.state not in ("CREATED", "VALIDATING", "FAILED", "ROLLED_BACK"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"job en état {job.state} — l'arrêter avant de le supprimer")
    # Volumes laissés sur le relais par un provisioning échoué ou une
    # migration abandonnée (05/12/2026) : sans ça ils y restaient attachés,
    # orphelins, et bloquaient les emplacements virtio. Mêmes règles que la
    # suppression d'un plan : une VM cible créée garde ses volumes.
    if not job.tgt_vm_uri:
        try:
            await _release_volumes(db, job)
        except fc.FusionComputeError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail=f"suppression des volumes sur FusionCompute impossible : {exc} "
                                       f"— job conservé") from exc
    await db.delete(job)
    await db.commit()


# ---------------------------------------------------------------------------
# Provisioning (CREATED/VALIDATING -> PROVISIONING -> SEEDING)
# ---------------------------------------------------------------------------
@router.post("/{job_id}/provision", response_model=JobOut)
async def provision_job(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                        _user: User = Depends(require_role("operator"))) -> dict:
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if job.state not in _PROVISIONABLE:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"provisioning impossible depuis l'état {job.state}")

    _set_state(job, "PROVISIONING")
    await _log(db, job.id, "provisioning démarré")
    await db.commit()

    source = await db.get(Endpoint, job.source_id)
    src_args = await _connection_args(db, source)
    try:
        disks = await run_in_threadpool(
            vsphere_bridge.list_disks, **src_args, instance_uuid=job.src_instance_uuid)
    except VSphereError as exc:
        _set_state(job, "VALIDATING")
        await _log(db, job.id, f"provisioning échoué (lecture des disques source) : {exc}", "error")
        await db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"connexion source impossible : {exc}") from exc

    plan_vm = (await db.execute(
        select(PlanVm).where(PlanVm.src_instance_uuid == job.src_instance_uuid,
                             PlanVm.plan_id == job.plan_id))).scalar_one_or_none()

    relay = await db.get(Relay, job.relay_id) if job.relay_id else None
    fc_client = None
    if relay is not None:
        target = await db.get(Endpoint, job.target_id)
        tgt_args = await _connection_args(db, target)
        try:
            fc_client = fc.FusionComputeClient(
                tgt_args["host"], tgt_args["user"], tgt_args["password"],
                port=target.port or fc.DEFAULT_API_PORT, verify=target.verify_tls)
        except fc.FusionComputeError as exc:
            _set_state(job, "VALIDATING")
            await _log(db, job.id, f"provisioning échoué (connexion FusionCompute) : {exc}", "error")
            await db.commit()
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail=f"connexion FusionCompute impossible : {exc}") from exc

    # Contrôle de place et création des volumes sous le même verrou : deux
    # provisionings lancés ensemble sur un relais passaient chacun le contrôle
    # puis le remplissaient à deux (10321078 au-delà de 25 disques virtio).
    relay_lock = _RELAY_LOCKS.setdefault(relay.id, asyncio.Lock()) if relay else contextlib.nullcontext()
    async with relay_lock:
        await _provision_volumes(db, job, disks, plan_vm, relay, fc_client)

    _set_state(job, "SEEDING")
    await _log(db, job.id, "provisioning terminé — prêt pour le seed")
    await db.commit()
    return await _load_job_full(db, job.id)


# Un verrou par relais, dans ce processus (uvicorn tourne sans --workers).
_RELAY_LOCKS: dict[uuid.UUID, asyncio.Lock] = {}


async def _provision_volumes(db: AsyncSession, job: Job, disks: list[dict], plan_vm: PlanVm | None,
                             relay: Relay | None, fc_client: fc.FusionComputeClient | None) -> None:
    if fc_client is not None and plan_vm is not None:
        try:
            problem = await run_in_threadpool(_capacity_problem, fc_client, relay, plan_vm, disks)
        except fc.FusionComputeError as exc:
            problem = f"vérification de capacité impossible : {exc}"
        if problem:
            fc_client.close()
            _set_state(job, "VALIDATING")
            await _log(db, job.id, f"provisioning refusé : {problem}", "error")
            await db.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=problem)

    volume_errors: list[str] = []
    try:
        relay_vm_id = relay.fc_vm_uri.rstrip("/").rsplit("/", 1)[-1] if relay else None
        for d in disks:
            job_disk = JobDisk(job_id=job.id, device_key=d["device_key"],
                               unit_number=d["unit_number"], src_path=d["src_path"],
                               capacity_bytes=d["capacity_bytes"], disk_mode=d["disk_mode"])
            if fc_client is not None and plan_vm is not None:
                # Même règle de dimensionnement que le POC local validé le
                # 17/09/2026 (relay/writer.py, §7.3 : capacité + secteur de
                # signature, arrondi au granule) — pas une nouvelle formule.
                quantity_gb = _volume_gb(d["capacity_bytes"])
                try:
                    resp = await run_in_threadpool(
                        fc_client.create_and_attach_volume, relay_vm_id,
                        name=f"v2fc-{job.id}-{d['device_key']}", quantity_gb=quantity_gb,
                        datastore_urn=_disk_datastore(plan_vm, d["device_key"])[0])
                    await run_in_threadpool(fc_client.wait_task, resp["taskUri"])
                    job_disk.tgt_volume_uri = resp["uri"]
                    volume = await run_in_threadpool(
                        fc_client.get_volume, resp["uri"].rstrip("/").rsplit("/", 1)[-1])
                    job_disk.tgt_dev_path = fc.guest_disk_path(volume["uuid"])
                    await _log(db, job.id,
                              f"volume {resp['urn']} créé et attaché au relais pour le disque {d['device_key']}")
                except fc.FusionComputeError as exc:
                    volume_errors.append(f"disque {d['device_key']} : {exc}")
                    await _log(db, job.id,
                              f"création du volume échouée pour le disque {d['device_key']} : {exc}", "error")
            db.add(job_disk)
        if fc_client is None:
            await _log(db, job.id,
                       "aucun relais assigné — provisioning FusionCompute sauté, "
                       "le round écrira dans le --target-dir local (mode POC)", "warning")
    finally:
        if fc_client is not None:
            fc_client.close()

    if volume_errors:
        # Sans volume cible, un seed écrirait silencieusement en local : le job
        # échoue. Les volumes déjà créés restent attachés au relais (leur URI
        # est dans job_disks) ; la suppression du job les détache et les supprime.
        _set_state(job, "FAILED")
        await _log(db, job.id, "provisioning échoué — aucun seed possible sans tous les "
                               "volumes cibles ; supprimer ce job (ses volumes sont libérés "
                               "du relais) et le recréer", "error")
        await db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="création de volume FusionCompute échouée — "
                                   + " ; ".join(volume_errors))


# Volumes virtio par VM sur FusionCompute (§7.4) : limite des disques
# attachables au relais, disque système compris.
_RELAY_VIRTIO_SLOTS = 25


def _volume_gb(capacity_bytes: int) -> int:
    """Taille du volume cible : capacité source + secteur de signature,
    arrondie au Gio supérieur (même règle que le provisioning)."""
    return -(-VolumeWriter.required_volume_size(capacity_bytes) // (1024 ** 3))


def _disk_datastore(plan_vm: PlanVm, device_key: int) -> tuple[str, str | None]:
    """Datastore cible (urn, nom) d'un disque : choix fait pour ce disque
    dans le plan (disk_mappings), sinon le datastore par défaut de la VM."""
    for m in plan_vm.disk_mappings or []:
        if m.get("device_key") == device_key and m.get("tgt_datastore_urn"):
            return m["tgt_datastore_urn"], m.get("tgt_datastore_name")
    return plan_vm.tgt_datastore_urn, plan_vm.tgt_datastore_name


def _capacity_problem(client: fc.FusionComputeClient, relay: Relay, plan_vm: PlanVm,
                      disks: list[dict]) -> str | None:
    """
    Avant de créer le moindre volume (26/10/2026) : refuse si un datastore
    cible n'a pas la place pour la taille provisionnée complète des disques
    qui lui sont destinés (volumes thin, mais un datastore plein en cours de
    copie est bien pire qu'un refus clair), ou si le relais n'a plus assez
    d'emplacements virtio. Les disques peuvent être répartis sur plusieurs
    datastores (03/12/2026) : contrôle par datastore.
    """
    needed: dict[str, list] = {}
    for d in disks:
        urn, name = _disk_datastore(plan_vm, d["device_key"])
        entry = needed.setdefault(urn, [name, 0])
        entry[1] += _volume_gb(d["capacity_bytes"])
    for urn, (name, needed_gb) in needed.items():
        ds = client.get_datastore(urn)
        free_gb = ds.get("actualFreeSizeGB", ds.get("freeSizeGB"))
        if free_gb is not None and needed_gb > free_gb:
            return (f"espace insuffisant sur le datastore {ds.get('name', name)} : "
                    f"{needed_gb} Go nécessaires, {free_gb} Go libres — choisir un autre datastore "
                    f"(ou répartir les disques) dans la page Cible FusionCompute du plan")
    relay_vm_id = relay.fc_vm_uri.rstrip("/").rsplit("/", 1)[-1]
    used = len(client.get_vm(relay_vm_id)["vmConfig"]["disks"])
    if used + len(disks) > _RELAY_VIRTIO_SLOTS:
        return (f"le relais porte déjà {used} disques sur {_RELAY_VIRTIO_SLOTS} possibles : "
                f"pas de place pour les {len(disks)} disque(s) de cette VM — terminer ou "
                f"supprimer d'autres migrations en cours d'abord")
    return None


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


# ---------------------------------------------------------------------------
# Contexte d'exécution pour `tools/v2fc_source.py job-run`
# ---------------------------------------------------------------------------
@router.get("/{job_id}/run-context", response_model=JobRunContext)
async def get_run_context(job_id: uuid.UUID, round: str,
                          db: AsyncSession = Depends(get_db),
                          _user: User = Depends(require_role("operator"))) -> dict:
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    kind = round.upper()
    legal = {"SEED": _SEED_STATES, "DELTA": _DELTA_STATES, "FINAL": _FINAL_STATES}.get(kind)
    if legal is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="round invalide")
    if job.state not in legal:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"round {kind} impossible depuis l'état {job.state}")

    existing = (await db.execute(
        select(SyncRound).where(SyncRound.job_id == job_id, SyncRound.kind == kind,
                                SyncRound.status == "running"))).scalar_one_or_none()
    if existing is None:
        round_no = (await db.execute(
            select(SyncRound).where(SyncRound.job_id == job_id))).scalars().all()
        round_row = SyncRound(job_id=job_id, round_no=len(round_no) + 1, kind=kind, status="running")
        db.add(round_row)
        if kind == "SEED":
            _set_state(job, "SEEDING")
        elif kind == "DELTA":
            _set_state(job, "SYNCING")
            _consume_delta_trigger(job)
        else:
            _set_state(job, "FINAL_DELTA")
        await db.flush()
    else:
        round_row = existing

    source = await db.get(Endpoint, job.source_id)
    job_disks = (await db.execute(select(JobDisk).where(JobDisk.job_id == job_id))).scalars().all()
    plan_vm = (await db.execute(
        select(PlanVm).where(PlanVm.src_instance_uuid == job.src_instance_uuid,
                             PlanVm.plan_id == job.plan_id))).scalar_one_or_none()
    await _log(db, job.id, f"round {kind} (#{round_row.round_no}) démarré (job-run)")
    await db.commit()
    return {
        "disks": [{"device_key": d.device_key, "tgt_dev_path": d.tgt_dev_path,
                   "volume_id": d.tgt_volume_uri} for d in job_disks],
        # mêmes cartes, même ordre que _target_nics à la finalisation
        "nics": [{"device_key": n["device_key"], "mac": n.get("mac") or "",
                  "keep_mac": bool(n.get("keep_mac"))}
                 for n in sorted((n for n in (plan_vm.nic_mappings or []) if n.get("tgt_network_urn")),
                                 key=lambda n: n["device_key"])] if plan_vm else [],
        "job_id": job.id, "round_id": round_row.id, "round_kind": kind,
        "round_no": round_row.round_no, "src_host": source.url, "src_port": source.port,
        "src_verify_tls": source.verify_tls, "vm_moref": job.src_vm_moref,
        "vm_instance_uuid": job.src_instance_uuid, "vm_name": job.src_vm_name,
    }


# ---------------------------------------------------------------------------
# Delta manuel ou planifié (26/10/2026) — remplace le delta périodique : le
# runner ne lance un delta que si `delta_requested` ou `delta_scheduled_at`
# échu (api/routers/runner.py).
# ---------------------------------------------------------------------------
def _next_daily(time_hhmm: str, tz_name: str, after: datetime) -> datetime:
    """Prochaine occurrence de « HH:MM » heure locale de `tz_name` strictement
    après `after` (UTC sans fuseau), rendue en UTC sans fuseau. Calcul en
    heure locale : un delta à 02:00 reste à 02:00 après un changement d'heure."""
    tz = ZoneInfo(tz_name)
    hour, minute = map(int, time_hhmm.split(":"))
    local_after = after.replace(tzinfo=timezone.utc).astimezone(tz)
    candidate = local_after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    while candidate.astimezone(timezone.utc).replace(tzinfo=None) <= after:
        candidate = (candidate + timedelta(days=1)).replace(hour=hour, minute=minute)
    return candidate.astimezone(timezone.utc).replace(tzinfo=None)


def _consume_delta_trigger(job: Job) -> None:
    """Au démarrage d'un delta : la demande manuelle est servie, et si
    l'heure quotidienne était échue, la prochaine occurrence est calculée."""
    job.delta_requested = False
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if job.delta_scheduled_at is not None and job.delta_scheduled_at <= now and job.delta_daily_time:
        job.delta_scheduled_at = _next_daily(job.delta_daily_time,
                                             job.delta_timezone or "UTC", now)


@router.post("/{job_id}/delta", response_model=JobOut)
async def request_delta(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                        _user: User = Depends(require_role("operator"))) -> dict:
    """« Lancer un delta maintenant » : le runner le démarre sous 15 s."""
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if job.state != "SYNCED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"delta impossible depuis l'état {job.state} "
                                   f"(il faut un job synchronisé, seed terminé)")
    if job.relay_id is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="job sans relais : lancer le delta avec la commande affichée")
    job.delta_requested = True
    await _log(db, job.id, "delta demandé manuellement")
    await db.commit()
    return await _load_job_full(db, job.id)


@router.put("/{job_id}/delta-schedule", response_model=JobOut)
async def set_delta_schedule(job_id: uuid.UUID, body: JobDeltaSchedule,
                             db: AsyncSession = Depends(get_db),
                             _user: User = Depends(require_role("operator"))) -> dict:
    """Delta chaque jour à `time` (heure locale de `timezone`), ou annulation (`time` null)."""
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if body.time is None:
        job.delta_daily_time = job.delta_timezone = job.delta_scheduled_at = None
        await _log(db, job.id, "delta quotidien annulé")
    else:
        try:
            ZoneInfo(body.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"fuseau horaire inconnu : {body.timezone}") from exc
        job.delta_daily_time, job.delta_timezone = body.time, body.timezone
        job.delta_scheduled_at = _next_daily(body.time, body.timezone,
                                             datetime.now(timezone.utc).replace(tzinfo=None))
        await _log(db, job.id, f"delta quotidien à {body.time} ({body.timezone})")
    await db.commit()
    return await _load_job_full(db, job.id)


# ---------------------------------------------------------------------------
# Avancement d'un round en cours (job-run, toutes les 5 s) — barre de
# progression de la page Migration. Pendant le round, bytes_transferred
# porte les octets parcourus ; le rapport de fin le remplace par les octets
# réellement écrits.
# ---------------------------------------------------------------------------
@router.post("/{job_id}/rounds/{round_id}/progress", status_code=status.HTTP_204_NO_CONTENT,
             response_model=None)
async def report_round_progress(job_id: uuid.UUID, round_id: uuid.UUID, body: JobRoundProgress,
                                db: AsyncSession = Depends(get_db),
                                _user: User = Depends(require_role("operator"))) -> None:
    round_row = await db.get(SyncRound, round_id)
    if round_row is None or round_row.job_id != job_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="round introuvable")
    if round_row.status != "running":
        return
    round_row.bytes_planned = body.bytes_planned
    round_row.bytes_transferred = body.bytes_done
    await db.commit()


# ---------------------------------------------------------------------------
# Rapport de fin de round (appelé par `job-run` après cmd_sync)
# ---------------------------------------------------------------------------
@router.patch("/{job_id}/rounds/{round_id}", response_model=JobOut)
async def report_round(job_id: uuid.UUID, round_id: uuid.UUID, body: JobRoundReport,
                       db: AsyncSession = Depends(get_db),
                       _user: User = Depends(require_role("operator"))) -> dict:
    job = await db.get(Job, job_id)
    round_row = await db.get(SyncRound, round_id)
    if job is None or round_row is None or round_row.job_id != job_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job ou round introuvable")

    round_row.status = body.status
    # Même piège que _set_state ci-dessus : sync_rounds.ended_at est
    # aussi un TIMESTAMP WITHOUT TIME ZONE.
    round_row.ended_at = datetime.now(timezone.utc).replace(tzinfo=None)
    round_row.bytes_transferred = body.bytes_written
    if body.duration_s is not None:
        await _log(db, job.id,
                  f"round {round_row.kind} (#{round_row.round_no}) : {body.status} en "
                  f"{body.duration_s:.0f} s, {(body.bytes_written or 0) / 2**20:,.0f} Mio écrits",
                  "error" if body.status == "failed" else "info")
    if body.error:
        await _log(db, job.id, f"erreur : {body.error}", "error")
    if body.guest_drivers is not None:
        # nouveau dict : une mutation en place de la colonne JSON ne serait
        # pas vue par SQLAlchemy
        job.spec = {**(job.spec or {}), "guest_drivers": body.guest_drivers}
        await _log(db, job.id, _guest_drivers_summary(body.guest_drivers),
                   "info" if body.guest_drivers.get("storage") == "ok" else "warning")

    for d in body.disks:
        job_disk = (await db.execute(
            select(JobDisk).where(JobDisk.job_id == job_id,
                                  JobDisk.device_key == d.device_key))).scalar_one_or_none()
        if job_disk is not None:
            prev = (await db.execute(
                select(DiskRound).join(SyncRound)
                .where(SyncRound.job_id == job_id, DiskRound.job_disk_id == job_disk.id)
                .order_by(SyncRound.round_no.desc()))).scalars().first()
            db.add(DiskRound(
                round_id=round_row.id, job_disk_id=job_disk.id,
                base_change_id=prev.next_change_id if prev else None,
                next_change_id=d.next_change_id,
                bytes_transferred=d.bytes_transferred,
                status=body.status))

    if body.status == "cbt_invalidated":
        job.cbt_reseed_count += 1
        _set_state(job, "SEEDING")
        await _log(db, job.id, "CBT invalidé — nouveau seed complet requis", "warning")
    elif body.status == "failed":
        # §4 I5 : un job interrompu doit rester reprenable, pas retomber en
        # FAILED terminal pour un incident réseau — l'état ne bouge pas,
        # l'utilisateur relance le même round (job-run est idempotent, cf. State).
        pass
    elif round_row.kind == "FINAL":
        await _finalize(db, job)
    else:
        _set_state(job, "SYNCED")
        await _refresh_source_network(db, job)

    await db.commit()
    return await _load_job_full(db, job.id)


async def _refresh_source_network(db: AsyncSession, job: Job) -> None:
    """Relevé des cartes et IP source (VM allumée : après un seed ou un
    delta). Une erreur vCenter n'empêche pas le rapport du round."""
    try:
        src_args = await _connection_args(db, await db.get(Endpoint, job.source_id))
        nics = await run_in_threadpool(_read_source_network, src_args, job.src_instance_uuid)
    except (VSphereError, HTTPException) as exc:
        await _log(db, job.id, f"relevé réseau de la VM source impossible : {exc}", "warning")
        return
    job.spec = {**(job.spec or {}),
                "network_source": _merge_source_network((job.spec or {}).get("network_source"), nics)}


@router.post("/{job_id}/network", response_model=JobOut)
async def refresh_network(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                          _user: User = Depends(require_role("viewer"))) -> dict:
    """Relit les cartes et IP de la VM source et, après la bascule, de la VM
    cible (IP remontées une fois les outils FusionCompute démarrés)."""
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    await _refresh_source_network(db, job)
    if job.tgt_vm_uri:
        target = await db.get(Endpoint, job.target_id)
        tgt_args = await _connection_args(db, target)

        def read_target() -> list[dict]:
            with fc.FusionComputeClient(tgt_args["host"], tgt_args["user"], tgt_args["password"],
                                        port=target.port or fc.DEFAULT_API_PORT,
                                        verify=target.verify_tls) as client:
                vm = client.get_vm(job.tgt_vm_uri.rstrip("/").rsplit("/", 1)[-1])
                return vm["vmConfig"].get("nics") or []
        try:
            job.spec = {**job.spec, "network_target": _target_network(
                await run_in_threadpool(read_target))}
        except fc.FusionComputeError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail=f"lecture de la VM cible impossible : {exc}") from exc
    await db.commit()
    return await _load_job_full(db, job.id)


_DRIVER_LABELS = {"ok": "présent", "inactive": "présent mais pas chargé au démarrage",
                  "absent": "absent", "unknown": "non déterminé"}


def _guest_drivers_summary(gd: dict) -> str:
    details = "; ".join(gd.get("details") or [])
    return ((f"conversion Linux : {gd['conversion']}. " if gd.get("conversion") else "")
            + f"pilotes virtio ({gd.get('product') or gd.get('os') or 'OS inconnu'}) : "
            f"stockage {_DRIVER_LABELS.get(gd.get('storage'), gd.get('storage'))}, "
            f"réseau {_DRIVER_LABELS.get(gd.get('network'), gd.get('network'))}"
            + (f" — {details}" if details else ""))


async def _finalize(db: AsyncSession, job: Job) -> None:
    """
    FINALIZING (§5) : détache les volumes du relais, crée la VM cible avec le
    matériel de la VM source, y attache les volumes, démarre si demandé.
    Reprenable (`POST /jobs/{id}/finalize`) : chaque étape déjà faite est
    sautée (volume déjà détaché, VM déjà créée, volume déjà attaché). En
    cas d'erreur, le job reste en FINALIZING avec l'erreur dans les logs.

    Corrigé le 26/10/2026 au premier essai réel (VM-WIN-01) : `osOptions`
    obligatoire, CPU/mémoire/firmware repris de la source au lieu de valeurs
    par défaut, disques attachés en IDE (voir `_TARGET_PCI_TYPE`).
    """
    _set_state(job, "FINALIZING")
    relay = await db.get(Relay, job.relay_id) if job.relay_id else None
    if relay is None:
        await _log(db, job.id,
                   "bascule finale : aucun relais assigné, impossible de créer/attacher "
                   "la VM cible réelle — job laissé en FINALIZING pour revue manuelle",
                   "warning")
        return

    source = await db.get(Endpoint, job.source_id)
    src_args = await _connection_args(db, source)
    try:
        hw = await run_in_threadpool(_source_hardware, src_args, job.src_instance_uuid)
    except VSphereError as exc:
        await _log(db, job.id, f"bascule finale : lecture de la VM source impossible : {exc}", "error")
        return

    target = await db.get(Endpoint, job.target_id)
    tgt_args = await _connection_args(db, target)
    plan_vm = (await db.execute(
        select(PlanVm).where(PlanVm.src_instance_uuid == job.src_instance_uuid,
                             PlanVm.plan_id == job.plan_id))).scalar_one_or_none()
    disks = sorted((await db.execute(select(JobDisk).where(JobDisk.job_id == job.id))).scalars().all(),
                   key=lambda d: d.device_key)
    relay_vm_id = relay.fc_vm_uri.rstrip("/").rsplit("/", 1)[-1]

    # Appels FusionCompute en thread et journal validé à chaque étape
    # (03/11/2026) : appelés directement, ils bloquaient la boucle de l'API
    # ~15 s (toute l'interface figée, popup de bascule compris) et les lignes
    # du journal n'apparaissaient qu'à la fin de la finalisation.
    async def call(fn, *args, **kwargs):
        return await run_in_threadpool(fn, *args, **kwargs)

    async def step(message: str, level: str = "info") -> None:
        await _log(db, job.id, message, level)
        await db.commit()

    await db.commit()
    try:
        fc_client = await call(fc.FusionComputeClient, tgt_args["host"], tgt_args["user"],
                               tgt_args["password"], port=target.port or fc.DEFAULT_API_PORT,
                               verify=target.verify_tls)
    except fc.FusionComputeError as exc:
        await _log(db, job.id, f"bascule finale échouée : {exc}", "error")
        return
    try:
        def vol_urn(jd: JobDisk) -> str:
            return f"urn:sites:{fc_client.site.id}:volumes:{jd.tgt_volume_uri.rstrip('/').rsplit('/', 1)[-1]}"

        on_relay = {d["volumeUrn"] for d in (await call(fc_client.get_vm, relay_vm_id))["vmConfig"]["disks"]}
        for jd in disks:
            if jd.tgt_volume_uri and vol_urn(jd) in on_relay:
                resp = await call(fc_client.detach_volume, relay_vm_id, vol_urn=vol_urn(jd))
                await call(fc_client.wait_task, resp["taskUri"])
                await step(f"volume {vol_urn(jd)} détaché du relais")

        if job.tgt_vm_uri is None:
            os_type, os_version, os_label = fc.pick_os_version(
                await call(fc_client.list_os_versions), hw["guest_name"], hw["guest_id"])
            # Aucun autre moyen documenté de choisir l'emplacement de la VM
            # cible : celui de la VM relais (§7.5, champ `location`).
            relay_vm_info = await call(fc_client.get_vm, relay_vm_id)
            create_resp = await call(
                fc_client.create_vm,
                name=job.src_vm_name, location_urn=relay_vm_info["location"],
                cpu_count=hw["cpu"], memory_mb=hw["memory_mb"],
                os_type=os_type, os_version=os_version,
                boot_firmware="UEFI" if hw["firmware"] == "efi" else "BIOS",
                nics=_target_nics(plan_vm))
            await call(fc_client.wait_task, create_resp["taskUri"])
            job.tgt_vm_uri = create_resp["uri"]
            await step(f"VM cible créée : {len(_target_nics(plan_vm))} carte(s) réseau, "
                       f"{hw['cpu']} vCPU, {hw['memory_mb']} Mo, "
                       f"{hw['firmware'].upper()}, OS « {os_label} » "
                       f"(source : {hw['guest_name']})")
        tgt_vm_id = job.tgt_vm_uri.rstrip("/").rsplit("/", 1)[-1]

        on_target = {d["volumeUrn"] for d in (await call(fc_client.get_vm, tgt_vm_id))["vmConfig"]["disks"]}
        virtio = _virtio_ready(job)
        for i, jd in enumerate(d for d in disks if d.tgt_volume_uri):
            if vol_urn(jd) in on_target:
                continue
            pci = "VIRTIO" if virtio or i >= _IDE_SLOTS else _TARGET_PCI_TYPE
            resp = await call(fc_client.attach_volume, tgt_vm_id, vol_urn=vol_urn(jd), pci_type=pci)
            await call(fc_client.wait_task, resp["taskUri"])
            await step(f"volume {vol_urn(jd)} attaché à la VM cible ({pci})")
        if not virtio and len(disks) > _IDE_SLOTS:
            await step(f"disques au-delà du {_IDE_SLOTS}e attachés en VIRTIO : visibles une "
                       f"fois les outils FusionCompute installés dans la VM", "warning")

        if job.spec.get("auto_restart"):
            resp = await call(fc_client.power_on, tgt_vm_id)
            await call(fc_client.wait_task, resp["taskUri"])
            await step("VM cible démarrée automatiquement sur FusionCompute")
        job.spec = {**job.spec, "network_target": _target_network(
            (await call(fc_client.get_vm, tgt_vm_id))["vmConfig"].get("nics") or [])}
    except fc.FusionComputeError as exc:
        await _log(db, job.id, f"bascule finale échouée : {exc}", "error")
        return
    finally:
        await call(fc_client.close)

    _set_state(job, "CUTOVER_DONE")
    if _virtio_ready(job):
        await _log(db, job.id, "bascule terminée — VM cible créée sur FusionCompute, disques "
                               "en VIRTIO (pilotes virtio présents dans l'OS copié)")
    else:
        await _log(db, job.id, "bascule terminée — VM cible créée sur FusionCompute. Disques en "
                               "IDE : installer les outils FusionCompute dans la VM avant de les "
                               "passer en VIRTIO (performances)")


def _target_nics(plan_vm: PlanVm | None) -> list[dict]:
    """Une carte FusionCompute par carte source mappée, dans l'ordre source,
    avec la MAC source si demandé (champ `mac` accepté par le VRM, vérifié le
    26/10/2026) ; plan antérieur au mapping par carte : la seule carte de
    tgt_network_urn."""
    if plan_vm is None:
        return []
    mapped = [n for n in (plan_vm.nic_mappings or []) if n.get("tgt_network_urn")]
    if mapped:
        return [{"portGroupUrn": n["tgt_network_urn"],
                 **({"mac": n["mac"]} if n.get("keep_mac") and n.get("mac") else {})}
                for n in sorted(mapped, key=lambda n: n["device_key"])]
    return [{"portGroupUrn": plan_vm.tgt_network_urn}] if plan_vm.tgt_network_urn else []


# Une VM venue de VMware n'a pas de pilote virtio (Windows en particulier :
# écran bleu INACCESSIBLE_BOOT_DEVICE au démarrage). IDE fonctionne sans
# pilote, mais FusionCompute n'en propose que 3 emplacements.
_TARGET_PCI_TYPE = "IDE"
_IDE_SLOTS = 3


def _virtio_ready(job: Job) -> bool:
    """Pilote virtio de stockage chargé au démarrage de l'OS copié, d'après
    la dernière inspection de job-run (après le delta final, conversion Linux
    comprise) : tous les disques peuvent alors être attachés en VIRTIO."""
    return ((job.spec or {}).get("guest_drivers") or {}).get("storage") == "ok"


def _shutdown_source(src_args: dict, instance_uuid: str) -> tuple[str, list[dict]]:
    """Cartes et IP de la VM source relevées juste avant son extinction
    (VMware Tools ne les remonte plus une fois éteinte), puis extinction."""
    with VSphereClient(src_args["host"], src_args["user"], src_args["password"],
                       port=src_args["port"], verify=src_args["verify_tls"]) as client:
        vm = client.find_vm(instance_uuid=instance_uuid)
        network = _source_network(vm)
        return vm.shutdown_guest(), network


# Ligne « Réseau » de la page Migration (03/11/2026) : cartes de la VM
# source (réseau VMware, IP remontées par VMware Tools) et de la VM cible
# (port group, MAC, IP remontées par les outils FusionCompute), conservées
# dans job.spec (`network_source`, `network_target`) : la source éteinte
# n'a plus d'IP, et la page ne doit pas interroger vCenter/VRM toutes les 5 s.
def _source_network(vm) -> list[dict]:
    ips: dict[int, list[str]] = {}
    for gnic in (vm.raw.guest.net if vm.raw.guest else None) or []:
        if gnic.deviceConfigId is not None and gnic.deviceConfigId >= 0:
            ips[gnic.deviceConfigId] = [ip for ip in (gnic.ipAddress or [])
                                        if not ip.lower().startswith("fe80:")]
    return [{"device_key": n["device_key"], "label": n["label"], "mac": n["mac"],
             "network": n["network"], "ips": ips.get(n["device_key"], [])}
            for n in vm.nics()]


def _read_source_network(src_args: dict, instance_uuid: str) -> list[dict]:
    with VSphereClient(src_args["host"], src_args["user"], src_args["password"],
                       port=src_args["port"], verify=src_args["verify_tls"]) as client:
        return _source_network(client.find_vm(instance_uuid=instance_uuid))


def _merge_source_network(previous: dict | None, nics: list[dict]) -> dict:
    """Relevé source : une carte sans IP (VM éteinte, Tools arrêtés) garde
    les IP du relevé précédent."""
    old = {n["device_key"]: n for n in (previous or {}).get("nics", [])}
    merged = [{**n, "ips": n["ips"] or old.get(n["device_key"], {}).get("ips", [])}
              for n in nics]
    return {"nics": merged, "read_at": datetime.now(timezone.utc).isoformat()}


def _target_network(fc_nics: list[dict]) -> dict:
    """Cartes de la VM cible FusionCompute, dans l'ordre de création (celui
    de `_target_nics`). `ip` vaut 0.0.0.0 tant que les outils FusionCompute
    ne remontent rien."""
    out = []
    for n in sorted(fc_nics, key=lambda n: n.get("sequenceNum", 0)):
        ips = [ip.strip() for ip in str(n.get("ipList") or n.get("ip") or "").replace(";", ",").split(",")]
        ips += [ip for ip in n.get("ips6") or [] if not str(ip).lower().startswith("fe80:")]
        out.append({"name": n.get("name", ""), "mac": n.get("mac", ""),
                    "network": n.get("portGroupName", ""),
                    "ips": [ip for ip in ips if ip and ip != "0.0.0.0"]})
    return {"nics": out, "read_at": datetime.now(timezone.utc).isoformat()}


def _power_on_source(src_args: dict, instance_uuid: str) -> bool:
    """Rallume la VM source si elle est éteinte ; False si déjà allumée."""
    with VSphereClient(src_args["host"], src_args["user"], src_args["password"],
                       port=src_args["port"], verify=src_args["verify_tls"]) as client:
        vm = client.find_vm(instance_uuid=instance_uuid)
        if vm.power_state != "poweredOff":
            return False
        vm.power_on_for_rollback()
        return True


def _stop_target_vm(tgt_args: dict, port: int | None, verify_tls: bool, vm_uri: str) -> str:
    """Arrêt propre de la VM cible (jamais forcé : en cas d'échec, l'arrêter
    à la main dans FusionCompute puis relancer le rollback). Renvoie ce qui a
    été fait, pour le journal."""
    vm_id = vm_uri.rstrip("/").rsplit("/", 1)[-1]
    with fc.FusionComputeClient(tgt_args["host"], tgt_args["user"], tgt_args["password"],
                                port=port or fc.DEFAULT_API_PORT, verify=verify_tls) as client:
        if client.get_vm(vm_id).get("status") == "stopped":
            return "déjà arrêtée"
        client.wait_task(client.power_off(vm_id, mode="safe")["taskUri"])
        return "arrêtée proprement"


def _source_hardware(src_args: dict, instance_uuid: str) -> dict:
    with VSphereClient(src_args["host"], src_args["user"], src_args["password"],
                       port=src_args["port"], verify=src_args["verify_tls"]) as client:
        vm = client.find_vm(instance_uuid=instance_uuid).raw
        cfg = vm.config
        # Nom remonté par VMware Tools (plus précis) s'il existe, sinon celui
        # déclaré dans la configuration de la VM.
        guest_name = (vm.guest.guestFullName if vm.guest else None) or cfg.guestFullName
        return {"cpu": cfg.hardware.numCPU, "memory_mb": cfg.hardware.memoryMB,
                "firmware": cfg.firmware or "bios", "guest_name": guest_name,
                "guest_id": cfg.guestId or ""}


@router.post("/{job_id}/finalize", response_model=JobOut)
async def retry_finalize(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                         _user: User = Depends(require_role("operator"))) -> dict:
    """Relance une finalisation restée en FINALIZING après une erreur."""
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if job.state != "FINALIZING":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"finalisation impossible depuis l'état {job.state}")
    await _log(db, job.id, "finalisation relancée")
    await _finalize(db, job)
    await db.commit()
    return await _load_job_full(db, job.id)


# ---------------------------------------------------------------------------
# Bascule (étape 8, « migrate now »)
# ---------------------------------------------------------------------------
@router.post("/{job_id}/cutover", response_model=JobOut)
async def start_cutover(job_id: uuid.UUID, body: JobCutoverRequest,
                        db: AsyncSession = Depends(get_db),
                        _user: User = Depends(require_role("operator"))) -> dict:
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if job.state not in _CUTOVER_FROM:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"bascule impossible depuis l'état {job.state}")

    job.spec = {**job.spec, "auto_restart": body.auto_restart}
    _set_state(job, "CUTOVER_PENDING")
    await _log(db, job.id, f"bascule démarrée (redémarrage auto : {body.auto_restart})")
    await db.commit()

    source = await db.get(Endpoint, job.source_id)
    src_args = await _connection_args(db, source)
    _set_state(job, "QUIESCING")
    await db.commit()
    try:
        mode, network = await run_in_threadpool(_shutdown_source, src_args, job.src_instance_uuid)
        job.spec = {**job.spec, "network_source": _merge_source_network(
            job.spec.get("network_source"), network)}
        await _log(db, job.id, f"VM source arrêtée ({mode}) — prêt pour le delta final")
    # OSError : DNS ou réseau vers vCenter (gaierror, timeout, TLS) — sans
    # lui le job restait bloqué en QUIESCING, sans log, sur un HTTP 500.
    except (VSphereError, OSError) as exc:
        _set_state(job, "SYNCED")
        await _log(db, job.id, f"extinction de la VM source échouée : {exc}", "error")
        await db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"extinction impossible : {exc}") from exc

    _set_state(job, "FINAL_DELTA")
    await db.commit()
    return await _load_job_full(db, job.id)


@router.post("/{job_id}/rollback", response_model=JobOut)
async def rollback_job(job_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                       _user: User = Depends(require_role("operator"))) -> dict:
    """
    Rollback = rallumer la source (§4, invariant I1/promesse de rollback) —
    jamais de suppression de la cible : l'utilisateur la nettoie lui-même s'il le
    souhaite, ce driver ne détruit rien de sa propre initiative (I1).

    03/11/2026 : la VM cible déjà démarrée est d'abord arrêtée (pas
    supprimée), sinon source et cible tournent avec le même nom et les mêmes
    IP. Erreur : le job reste en ROLLBACK, rollback relançable.
    """
    job = await db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    if job.state not in _ROLLBACK_FROM:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"rollback impossible depuis l'état {job.state}")

    source = await db.get(Endpoint, job.source_id)
    src_args = await _connection_args(db, source)
    _set_state(job, "ROLLBACK")
    await _log(db, job.id, "rollback démarré")
    await db.commit()

    if job.tgt_vm_uri:
        target = await db.get(Endpoint, job.target_id)
        tgt_args = await _connection_args(db, target)
        try:
            stopped = await run_in_threadpool(_stop_target_vm, tgt_args, target.port,
                                              target.verify_tls, job.tgt_vm_uri)
        except fc.FusionComputeError as exc:
            await _log(db, job.id, f"rollback échoué (arrêt de la VM cible) : {exc} — "
                                   f"l'arrêter dans FusionCompute puis relancer le rollback",
                       "error")
            await db.commit()
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                detail=f"arrêt de la VM cible impossible : {exc}") from exc
        await _log(db, job.id, f"VM cible FusionCompute {stopped} (conservée, non supprimée)")
        await db.commit()

    try:
        powered_on = await run_in_threadpool(_power_on_source, src_args, job.src_instance_uuid)
    except VSphereError as exc:
        await _log(db, job.id, f"rollback échoué (VM source) : {exc}", "error")
        await db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail=f"redémarrage de la source impossible : {exc}") from exc
    await _log(db, job.id, "VM source redémarrée — rollback effectué" if powered_on
               else "VM source déjà allumée — rollback effectué")

    _set_state(job, "ROLLED_BACK")
    await db.commit()
    return await _load_job_full(db, job.id)


# ---------------------------------------------------------------------------
# Logs (onglet Logs, alimenté par job-run et par ce routeur lui-même)
# ---------------------------------------------------------------------------
@router.post("/{job_id}/logs", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def push_logs(job_id: uuid.UUID, body: JobLogsIn, db: AsyncSession = Depends(get_db),
                    _user: User = Depends(require_role("operator"))) -> None:
    if await db.get(Job, job_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job introuvable")
    for entry in body.entries:
        db.add(JobLogEntry(job_id=job_id, level=entry.level, message=entry.message))
    await db.commit()


@router.get("/{job_id}/logs", response_model=JobLogsOut)
async def get_logs(job_id: uuid.UUID, since: datetime | None = None,
                   db: AsyncSession = Depends(get_db),
                   _user: User = Depends(require_role("viewer"))) -> dict:
    query = select(JobLogEntry).where(JobLogEntry.job_id == job_id)
    if since is not None:
        query = query.where(JobLogEntry.at > since)
    query = query.order_by(JobLogEntry.at).limit(500)
    result = await db.execute(query)
    return {"entries": list(result.scalars())}
