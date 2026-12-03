import { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  api,
  EndpointOut,
  FcDatastore,
  FcNetwork,
  PlanOut,
  PlanVmMappingUpdate,
  PlanVmOut,
  SourceDisk,
  SourceNic,
} from "../api";

/**
 * Étapes 3-5 du flux voulu (17/09/2026) : choisir un
 * environnement FusionCompute cible pour le plan, puis, pour chaque VM du
 * plan, choisir le datastore et le réseau de destination — un réseau par
 * carte réseau de la VM source (26/10/2026, cartes lues sur le vCenter).
 * Le datastore choisi pour la VM est celui par défaut ; chaque disque peut
 * aller sur un autre (03/12/2026), quand la VM ne tient pas sur une LUN.
 *
 * Volontairement séparée de Plans.tsx : la sélection de VM (Inventory.tsx)
 * et le mapping cible sont deux moments différents du flux, avec des
 * données différentes (l'un lit un vCenter/ESXi, l'autre un VRM
 * FusionCompute) — les mélanger dans un seul écran aurait rendu les deux
 * plus confus.
 */
export default function PlanTargetPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();

  const [plan, setPlan] = useState<PlanOut | null>(null);
  const [endpoints, setEndpoints] = useState<EndpointOut[]>([]);
  const [datastores, setDatastores] = useState<FcDatastore[]>([]);
  const [networks, setNetworks] = useState<FcNetwork[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [resourcesLoading, setResourcesLoading] = useState(false);
  const [selectedTarget, setSelectedTarget] = useState("");
  const [settingTarget, setSettingTarget] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [pendingMapping, setPendingMapping] = useState<
    Record<string, { datastoreUrn: string; networkUrn: string }>
  >({});
  // Cartes réseau source par VM de plan (undefined : pas encore lues ou
  // vCenter injoignable -> repli sur un seul réseau par VM).
  const [sourceNics, setSourceNics] = useState<Record<string, SourceNic[]> | null>(null);
  const [nicsError, setNicsError] = useState<string | null>(null);
  // Choix en cours par VM puis par clé de carte ("" = ne pas recréer).
  const [pendingNics, setPendingNics] = useState<Record<string, Record<number, string>>>({});
  const [pendingKeepMac, setPendingKeepMac] = useState<Record<string, Record<number, boolean>>>({});
  // Disques source par VM de plan, et choix en cours par clé de disque
  // ("" = datastore par défaut de la VM).
  const [sourceDisks, setSourceDisks] = useState<Record<string, SourceDisk[]> | null>(null);
  const [disksError, setDisksError] = useState<string | null>(null);
  const [pendingDisks, setPendingDisks] = useState<Record<string, Record<number, string>>>({});

  const fcEndpoints = useMemo(
    () => endpoints.filter((e) => e.kind === "fusioncompute"),
    [endpoints],
  );

  function loadPlanAndEndpoints() {
    if (!id) return;
    setLoading(true);
    setError(null);
    Promise.all([api.getPlan(id), api.listEndpoints()])
      .then(([p, eps]) => {
        setPlan(p);
        setEndpoints(eps);
      })
      .catch((e) => setError(String(e)))
      .finally(() => setLoading(false));
  }

  useEffect(loadPlanAndEndpoints, [id]);

  function loadResources(targetId: string, refresh = false) {
    setResourcesLoading(true);
    setError(null);
    Promise.all([
      api.getFcDatastores(targetId, refresh),
      api.getFcNetworks(targetId, refresh),
    ])
      .then(([ds, nets]) => {
        setDatastores(ds.datastores);
        setNetworks(nets.networks);
      })
      .catch((e) => setError(String(e)))
      .finally(() => setResourcesLoading(false));
  }

  useEffect(() => {
    if (plan?.target_id) loadResources(plan.target_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [plan?.target_id]);

  useEffect(() => {
    if (!id || !plan?.target_id) return;
    setNicsError(null);
    api.getPlanSourceNics(id)
      .then(setSourceNics)
      .catch((e) => setNicsError(String(e)));
    setDisksError(null);
    api.getPlanSourceDisks(id)
      .then(setSourceDisks)
      .catch((e) => setDisksError(String(e)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, plan?.target_id]);

  // Datastore propre à un disque ("" = celui de la VM) : choix en cours,
  // sinon mapping enregistré.
  function diskTarget(vm: PlanVmOut, disk: SourceDisk): string {
    const pending = pendingDisks[vm.id]?.[disk.device_key];
    if (pending !== undefined) return pending;
    return vm.disk_mappings.find((m) => m.device_key === disk.device_key)?.tgt_datastore_urn ?? "";
  }

  // Taille provisionnée par datastore pour une VM (même arrondi que le
  // provisioning : capacité + secteur de signature, au Gio supérieur), pour
  // prévenir avant le seed qu'une LUN ne suffira pas.
  function neededByDatastore(vm: PlanVmOut, vmDs: string): Record<string, number> {
    const out: Record<string, number> = {};
    for (const disk of sourceDisks?.[vm.id] ?? []) {
      const urn = diskTarget(vm, disk) || vmDs;
      if (!urn) continue;
      out[urn] = (out[urn] ?? 0) + Math.ceil((disk.capacity_bytes + 512) / 1024 ** 3);
    }
    return out;
  }

  // Réseau cible affiché pour une carte : choix en cours, sinon mapping
  // enregistré, sinon (plan d'avant le mapping par carte) l'ancien réseau
  // unique pour la première carte.
  function nicTarget(vm: PlanVmOut, nic: SourceNic, index: number): string {
    const pending = pendingNics[vm.id]?.[nic.device_key];
    if (pending !== undefined) return pending;
    const saved = vm.nic_mappings.find((m) => m.device_key === nic.device_key);
    if (saved) return saved.tgt_network_urn ?? "";
    return index === 0 && vm.nic_mappings.length === 0 ? vm.tgt_network_urn ?? "" : "";
  }

  function nicKeepMac(vm: PlanVmOut, nic: SourceNic): boolean {
    const pending = pendingKeepMac[vm.id]?.[nic.device_key];
    if (pending !== undefined) return pending;
    return vm.nic_mappings.find((m) => m.device_key === nic.device_key)?.keep_mac ?? false;
  }

  function setPendingNic(vmId: string, deviceKey: number, urn: string) {
    setPendingNics((prev) => ({ ...prev, [vmId]: { ...prev[vmId], [deviceKey]: urn } }));
  }

  async function submitTarget() {
    if (!id || !selectedTarget) return;
    setSettingTarget(true);
    setError(null);
    try {
      const updated = await api.setPlanTarget(id, selectedTarget);
      setPlan(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSettingTarget(false);
    }
  }

  function pendingFor(vmId: string) {
    return pendingMapping[vmId] ?? { datastoreUrn: "", networkUrn: "" };
  }

  function setPending(vmId: string, patch: Partial<{ datastoreUrn: string; networkUrn: string }>) {
    setPendingMapping((prev) => ({ ...prev, [vmId]: { ...pendingFor(vmId), ...patch } }));
  }

  // Corps du PUT /mapping pour une VM, ou null si rien n'est choisi.
  // Bug corrigé le 17/09/2026 : un <select> non retouché depuis le
  // chargement vaut "" dans pending — on retombe sur la valeur affichée
  // (vm.tgt_*), comme le rendu JSX (currentDs/currentNet).
  function mappingBody(vm: PlanVmOut): PlanVmMappingUpdate | null {
    const pending = pendingFor(vm.id);
    const dsUrn = pending.datastoreUrn || vm.tgt_datastore_urn || "";
    const netUrn = pending.networkUrn || vm.tgt_network_urn || "";
    const nics = sourceNics?.[vm.id];
    const anyNet = nics && nics.length > 0
      ? nics.some((nic, i) => nicTarget(vm, nic, i) !== "")
      : !!netUrn;
    const disks = sourceDisks?.[vm.id];
    const anyDisk = !!disks && disks.some((d) => diskTarget(vm, d) !== "");
    if (!dsUrn && !anyNet && !anyDisk) return null;
    const ds = datastores.find((d) => d.urn === dsUrn);
    const net = networks.find((n) => n.urn === netUrn);
    return {
      datastore_urn: dsUrn || null,
      datastore_name: ds?.name ?? (dsUrn ? vm.tgt_datastore_name : null),
      ...(disks && disks.length > 0
        ? {
            disks: disks.map((disk) => {
              const urn = diskTarget(vm, disk);
              const saved = vm.disk_mappings.find((m) => m.device_key === disk.device_key);
              return {
                device_key: disk.device_key, label: disk.label, capacity_bytes: disk.capacity_bytes,
                tgt_datastore_urn: urn || null,
                tgt_datastore_name: urn
                  ? datastores.find((d) => d.urn === urn)?.name ?? saved?.tgt_datastore_name ?? null
                  : null,
              };
            }),
          }
        : {}),
      ...(nics && nics.length > 0
        ? {
            nics: nics.map((nic, i) => {
              const urn = nicTarget(vm, nic, i);
              return {
                device_key: nic.device_key, label: nic.label, adapter: nic.adapter,
                mac: nic.mac, src_network: nic.network,
                tgt_network_urn: urn || null,
                tgt_network_name: urn ? networks.find((n) => n.urn === urn)?.name ?? null : null,
                keep_mac: nicKeepMac(vm, nic),
              };
            }),
          }
        : {
            network_urn: netUrn || null,
            network_name: net?.name ?? (netUrn ? vm.tgt_network_name : null),
          }),
    };
  }

  // Un seul bouton pour tout le plan (27/10/2026) : enregistre chaque VM
  // ayant au moins un datastore ou un réseau choisi, l'une après l'autre.
  // Les choix en cours ne sont effacés qu'après succès complet, pour ne
  // rien perdre si une VM est refusée par le serveur.
  async function saveAll() {
    if (!id || !plan) return;
    setSaving(true);
    setError(null);
    setSaved(false);
    const failures: string[] = [];
    let updated: PlanOut | null = null;
    for (const vm of plan.vms) {
      const body = mappingBody(vm);
      if (!body) continue;
      try {
        updated = await api.setPlanVmMapping(id, vm.id, body);
      } catch (err) {
        failures.push(`${vm.src_vm_name} : ${err instanceof Error ? err.message : String(err)}`);
      }
    }
    if (updated) setPlan(updated);
    if (failures.length > 0) {
      setError(`Enregistrement refusé — ${failures.join(" ; ")}`);
    } else {
      setPendingMapping({});
      setPendingNics({});
      setPendingKeepMac({});
      setPendingDisks({});
      setSaved(true);
      window.setTimeout(() => setSaved(false), 2000);
    }
    setSaving(false);
  }

  return (
    <>
      <button className="secondary" onClick={() => navigate("/plans")}>
        ← Plans
      </button>
      <h1>Cible FusionCompute — {plan?.name ?? "…"}</h1>
      <p className="muted">
        Étapes 3 à 5 : connexion à un environnement FusionCompute, puis choix du datastore (par
        défaut pour la VM, et au besoin un autre par disque si la VM ne tient pas sur une LUN) et,
        pour chaque carte réseau de la VM source, du réseau de destination. Une carte laissée sur
        « ne pas recréer » n'existera pas sur la VM migrée. « Conserver la MAC » recrée la carte
        avec l'adresse MAC source : ne rallume pas la VM source (rollback) en même temps que la VM
        migrée sur le même réseau, les deux auraient la même MAC.
      </p>

      {error && <p className="error">{error}</p>}
      {nicsError && (
        <p className="muted">
          Cartes réseau source illisibles ({nicsError}) — un seul réseau par VM en attendant.
        </p>
      )}
      {disksError && (
        <p className="muted">
          Disques source illisibles ({disksError}) — un seul datastore par VM en attendant.
        </p>
      )}
      {loading && <p className="muted">Chargement…</p>}

      {!loading && plan && !plan.target_id && (
        <div className="card" style={{ maxWidth: 480 }}>
          <h2>1. Choisir l'environnement FusionCompute cible</h2>
          {fcEndpoints.length === 0 ? (
            <p className="muted">
              Aucun endpoint FusionCompute déclaré — ajoutez-en un depuis la page{" "}
              <a href="/endpoints" onClick={(e) => { e.preventDefault(); navigate("/endpoints"); }}>
                Environnements
              </a>{" "}
              (type « FusionCompute — VRM »).
            </p>
          ) : (
            <div className="form-row">
              <label>Environnement</label>
              <select value={selectedTarget} onChange={(e) => setSelectedTarget(e.target.value)}>
                <option value="">— choisir —</option>
                {fcEndpoints.map((ep) => (
                  <option key={ep.id} value={ep.id}>
                    {ep.name} ({ep.url}:{ep.port})
                  </option>
                ))}
              </select>
              <button disabled={!selectedTarget || settingTarget} onClick={submitTarget}>
                {settingTarget ? "Connexion…" : "Définir la cible"}
              </button>
            </div>
          )}
        </div>
      )}

      {!loading && plan && plan.target_id && (
        <>
          <p className="muted">
            Cible : {endpoints.find((e) => e.id === plan.target_id)?.name ?? plan.target_id}{" "}
            <button className="secondary" onClick={() => loadResources(plan.target_id!, true)}>
              rafraîchir datastores/réseaux
            </button>
          </p>

          {resourcesLoading && (
            <p className="muted">Connexion au VRM, listage des datastores et des réseaux…</p>
          )}

          {!resourcesLoading && (
            <table>
              <thead>
                <tr>
                  <th>VM</th>
                  <th>Datastore cible (VM, puis par disque)</th>
                  <th>Réseaux (une ligne par carte source)</th>
                </tr>
              </thead>
              <tbody>
                {plan.vms.map((vm) => {
                  const pending = pendingFor(vm.id);
                  const currentDs = pending.datastoreUrn || vm.tgt_datastore_urn || "";
                  const currentNet = pending.networkUrn || vm.tgt_network_urn || "";
                  const nics = sourceNics?.[vm.id];
                  const disks = sourceDisks?.[vm.id];
                  const needed = neededByDatastore(vm, currentDs);
                  const tooSmall = Object.entries(needed).filter(([urn, gb]) => {
                    const free = datastores.find((d) => d.urn === urn)?.actual_free_gb;
                    return free != null && gb > free;
                  });
                  return (
                    <tr key={vm.id}>
                      <td>{vm.src_vm_name}</td>
                      <td>
                        <select
                          value={currentDs}
                          onChange={(e) => setPending(vm.id, { datastoreUrn: e.target.value })}
                        >
                          <option value="">— aucun —</option>
                          {datastores.map((ds) => (
                            <option key={ds.urn} value={ds.urn}>
                              {ds.name}
                              {ds.actual_free_gb != null ? ` (${ds.actual_free_gb} Go libres)` : ""}
                            </option>
                          ))}
                        </select>
                        {vm.tgt_datastore_name && !pending.datastoreUrn && (
                          <div className="muted">actuel : {vm.tgt_datastore_name}</div>
                        )}
                        {disks && disks.length > 0 && disks.map((disk) => (
                          <div key={disk.device_key} style={{ marginTop: 6 }}>
                            <div className="muted">
                              {disk.label} · {Math.ceil(disk.capacity_bytes / 1024 ** 3)} Go
                            </div>
                            <select
                              value={diskTarget(vm, disk)}
                              onChange={(e) => setPendingDisks((prev) => ({
                                ...prev,
                                [vm.id]: { ...prev[vm.id], [disk.device_key]: e.target.value },
                              }))}
                            >
                              <option value="">— datastore de la VM —</option>
                              {datastores.map((ds) => (
                                <option key={ds.urn} value={ds.urn}>
                                  {ds.name}
                                  {ds.actual_free_gb != null ? ` (${ds.actual_free_gb} Go libres)` : ""}
                                </option>
                              ))}
                            </select>
                          </div>
                        ))}
                        {tooSmall.map(([urn, gb]) => {
                          const ds = datastores.find((d) => d.urn === urn);
                          return (
                            <div key={urn} className="error">
                              {ds?.name} : {gb} Go nécessaires, {ds?.actual_free_gb} Go libres —
                              placer certains disques sur un autre datastore
                            </div>
                          );
                        })}
                      </td>
                      <td>
                        {nics && nics.length > 0 ? (
                          nics.map((nic, i) => (
                            <div key={nic.device_key} style={{ marginBottom: 6 }}>
                              <div className="muted">
                                {nic.label} · {nic.adapter} · {nic.mac} — source : {nic.network || "?"}
                              </div>
                              <select
                                value={nicTarget(vm, nic, i)}
                                onChange={(e) => setPendingNic(vm.id, nic.device_key, e.target.value)}
                              >
                                <option value="">— ne pas recréer cette carte —</option>
                                {networks.map((net) => (
                                  <option key={net.urn} value={net.urn}>
                                    {net.dvswitch_name} / {net.name}
                                    {net.vlan_id != null ? ` (VLAN ${net.vlan_id})` : ""}
                                  </option>
                                ))}
                              </select>
                              <label className="muted" style={{ marginLeft: 8 }}>
                                <input
                                  type="checkbox"
                                  disabled={!nicTarget(vm, nic, i)}
                                  checked={nicKeepMac(vm, nic)}
                                  onChange={(e) => setPendingKeepMac((prev) => ({
                                    ...prev,
                                    [vm.id]: { ...prev[vm.id], [nic.device_key]: e.target.checked },
                                  }))}
                                />{" "}
                                conserver la MAC
                              </label>
                            </div>
                          ))
                        ) : (
                        <>
                        {sourceNics === null && !nicsError && (
                          <div className="muted">lecture des cartes réseau source…</div>
                        )}
                        {nics && nics.length === 0 && (
                          <div className="muted">aucune carte réseau sur la VM source</div>
                        )}
                        <select
                          value={currentNet}
                          onChange={(e) => setPending(vm.id, { networkUrn: e.target.value })}
                        >
                          <option value="">— aucun —</option>
                          {networks.map((net) => (
                            <option key={net.urn} value={net.urn}>
                              {net.dvswitch_name} / {net.name}
                              {net.vlan_id != null ? ` (VLAN ${net.vlan_id})` : ""}
                            </option>
                          ))}
                        </select>
                        {vm.tgt_network_name && !pending.networkUrn && (
                          <div className="muted">actuel : {vm.tgt_network_name}</div>
                        )}
                        </>
                        )}
                      </td>
                    </tr>
                  );
                })}
                {plan.vms.length === 0 && (
                  <tr>
                    <td colSpan={3} className="muted">
                      Ce plan ne contient aucune VM.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          )}

          {!resourcesLoading && plan.vms.length > 0 && (
            <p>
              <button
                disabled={saving || !plan.vms.some((vm) => mappingBody(vm) !== null)}
                onClick={saveAll}
              >
                {saving ? "Enregistrement…" : "Enregistrer le plan"}
              </button>
              {saved && <span className="muted"> enregistré ✓</span>}
            </p>
          )}
        </>
      )}
    </>
  );
}
