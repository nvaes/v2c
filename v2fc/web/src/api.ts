/**
 * Client HTTP minimal — jette une erreur lisible sur tout statut >= 400.
 * Le jeton est gardé en mémoire de module + sessionStorage (pour survivre
 * à un rechargement de page), jamais renvoyé nulle part ailleurs qu'ici.
 */
const TOKEN_KEY = "v2fc_token";

export function getToken(): string | null {
  return sessionStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null): void {
  if (token) sessionStorage.setItem(TOKEN_KEY, token);
  else sessionStorage.removeItem(TOKEN_KEY);
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const token = getToken();
  const headers = new Headers(options.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (options.body && !(options.body instanceof URLSearchParams)) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(`/api/v1${path}`, { ...options, headers });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail ?? JSON.stringify(body);
    } catch {
      /* corps non JSON, on garde statusText */
    }
    throw new Error(`${res.status} : ${detail}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const api = {
  async login(email: string, password: string): Promise<string> {
    const body = new URLSearchParams({ username: email, password });
    const data = await request<{ access_token: string }>("/auth/login", {
      method: "POST",
      body,
    });
    return data.access_token;
  },
  me: () => request<UserOut>("/auth/me"),
  changeOwnPassword: (current_password: string, new_password: string) =>
    request<void>("/auth/password", {
      method: "POST", body: JSON.stringify({ current_password, new_password }),
    }),
  listUsers: () => request<UserOut[]>("/users"),
  runnerStatus: () => request<RunnerStatus>("/runner/status"),
  planReport: (id: string) => request<PlanReport>(`/plans/${id}/report`),
  createUser: (body: { email: string; password: string; role: Role }) =>
    request<UserOut>("/users", { method: "POST", body: JSON.stringify(body) }),
  updateUser: (id: string, body: { role?: Role; is_active?: boolean; password?: string }) =>
    request<UserOut>(`/users/${id}`, { method: "PATCH", body: JSON.stringify(body) }),

  listEndpoints: () => request<EndpointOut[]>("/endpoints"),
  createEndpoint: (body: EndpointCreate) =>
    request<EndpointOut>("/endpoints", { method: "POST", body: JSON.stringify(body) }),
  probeEndpoint: (id: string) =>
    request<ProbeResult>(`/endpoints/${id}/probe`, { method: "POST" }),
  deleteEndpoint: (id: string) =>
    request<void>(`/endpoints/${id}`, { method: "DELETE" }),
  getInventory: (id: string, refresh = false) =>
    request<InventoryResponse>(`/endpoints/${id}/inventory${refresh ? "?refresh=true" : ""}`),
  getInventoryProgress: (id: string) =>
    request<InventoryProgress>(`/endpoints/${id}/inventory/progress`),
  getFcDatastores: (id: string, refresh = false) =>
    request<FcDatastoresResponse>(`/endpoints/${id}/datastores${refresh ? "?refresh=true" : ""}`),
  getFcNetworks: (id: string, refresh = false) =>
    request<FcNetworksResponse>(`/endpoints/${id}/networks${refresh ? "?refresh=true" : ""}`),

  listPlans: () => request<PlanOut[]>("/plans"),
  getPlan: (id: string) => request<PlanOut>(`/plans/${id}`),
  // withJobs : supprime aussi les jobs (et les volumes FusionCompute des
  // migrations non terminées).
  deletePlan: (id: string, withJobs = false) =>
    request<void>(`/plans/${id}${withJobs ? "?with_jobs=true" : ""}`, { method: "DELETE" }),
  // Suppression avec journal en direct (NDJSON, une ligne par étape).
  // Rejette sur une erreur HTTP (409, 404…) ou sur la ligne `error` finale.
  async deletePlanStream(
    id: string, withJobs: boolean, onLine: (line: PlanDeleteLogLine) => void,
  ): Promise<void> {
    const token = getToken();
    const headers = new Headers();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const res = await fetch(
      `/api/v1/plans/${id}?stream=true${withJobs ? "&with_jobs=true" : ""}`,
      { method: "DELETE", headers },
    );
    if (!res.ok) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        detail = body.detail ?? JSON.stringify(body);
      } catch {
        /* corps non JSON, on garde statusText */
      }
      throw new Error(`${res.status} : ${detail}`);
    }
    const reader = res.body!.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      for (const raw of lines) {
        if (!raw.trim()) continue;
        const line = JSON.parse(raw);
        if (line.error) throw new Error(line.error);
        if (line.done) return;
        onLine(line);
      }
    }
    throw new Error("connexion interrompue — la suppression continue côté serveur, rafraîchir la page");
  },
  // migration complète : plans générés depuis le dernier inventaire connu
  autoPlans: (body: PlanAutoRequest) =>
    request<PlanAutoResponse>("/plans/auto", { method: "POST", body: JSON.stringify(body) }),
  createPlan: (body: PlanCreate) =>
    request<PlanOut>("/plans", { method: "POST", body: JSON.stringify(body) }),
  planPreflight: (id: string) =>
    request<PlanPreflightResponse>(`/plans/${id}/preflight`),
  setPlanTarget: (planId: string, targetId: string) =>
    request<PlanOut>(`/plans/${planId}/target`, {
      method: "PUT",
      body: JSON.stringify({ target_id: targetId }),
    }),
  getPlanSourceNics: (planId: string) =>
    request<Record<string, SourceNic[]>>(`/plans/${planId}/source-nics`),
  // Disques par id de VM de plan (choix du datastore disque par disque).
  getPlanSourceDisks: (planId: string) =>
    request<Record<string, SourceDisk[]>>(`/plans/${planId}/source-disks`),
  // OS invité par id de VM de plan (VM introuvable sur la source : absente).
  getPlanSourceGuests: (planId: string) =>
    request<Record<string, SourceGuest>>(`/plans/${planId}/source-guests`),
  setPlanVmMapping: (planId: string, planVmId: string, body: PlanVmMappingUpdate) =>
    request<PlanOut>(`/plans/${planId}/vms/${planVmId}/mapping`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  // -- relais (VM agent FusionCompute, §7.1/§13) --------------------------
  listRelays: () => request<RelayOut[]>("/relays"),
  // emplacements virtio occupés sur chaque relais, lus en direct sur FusionCompute
  relaysCapacity: () => request<RelayCapacity[]>("/relays/capacity"),
  createRelay: (body: RelayCreate) =>
    request<RelayOut>("/relays", { method: "POST", body: JSON.stringify(body) }),
  deleteRelay: (id: string) => request<void>(`/relays/${id}`, { method: "DELETE" }),

  // -- jobs de migration (onglets Migration/Logs, §5, 17/09/2026) ---------
  listJobs: () => request<JobOut[]>("/jobs"),
  getJob: (id: string) => request<JobOut>(`/jobs/${id}`),
  createJob: (body: JobCreate) =>
    request<JobOut>("/jobs", { method: "POST", body: JSON.stringify(body) }),
  deleteJob: (id: string) => request<void>(`/jobs/${id}`, { method: "DELETE" }),
  provisionJob: (id: string) => request<JobOut>(`/jobs/${id}/provision`, { method: "POST" }),
  cutoverJob: (id: string, autoRestart: boolean) =>
    request<JobOut>(`/jobs/${id}/cutover`, {
      method: "POST",
      body: JSON.stringify({ auto_restart: autoRestart }),
    }),
  rollbackJob: (id: string) => request<JobOut>(`/jobs/${id}/rollback`, { method: "POST" }),
  finalizeJob: (id: string) => request<JobOut>(`/jobs/${id}/finalize`, { method: "POST" }),
  requestDelta: (id: string) => request<JobOut>(`/jobs/${id}/delta`, { method: "POST" }),
  refreshJobNetwork: (id: string) => request<JobOut>(`/jobs/${id}/network`, { method: "POST" }),
  // time « HH:MM » chaque jour, heure locale du navigateur (null = annuler)
  setDeltaSchedule: (id: string, time: string | null) =>
    request<JobOut>(`/jobs/${id}/delta-schedule`, {
      method: "PUT",
      body: JSON.stringify({ time, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone }),
    }),
  getJobLogs: (id: string, since?: string) =>
    request<JobLogsOut>(`/jobs/${id}/logs${since ? `?since=${encodeURIComponent(since)}` : ""}`),
};

// -- types miroir de api/schemas.py ---------------------------------------
export interface EndpointOut {
  id: string; kind: string; name: string; url: string; port: number; verify_tls: boolean;
  last_probe_at: string | null; last_probe_ok: boolean | null;
}
export interface EndpointCreate {
  kind: "vcenter" | "fusioncompute"; name: string; url: string; port: number;
  username: string; password: string; verify_tls: boolean;
}
export interface ProbeResult {
  ok: boolean; message: string; platform: string | null; tls_fingerprint_sha1: string | null;
}
export interface InventoryVm {
  moref: string; instance_uuid: string; name: string; power_state: string;
  guest_id: string; firmware: string; num_disks: number; disk_capacity_gb: number;
  cbt_enabled: boolean;
  migratable: boolean; preflight_findings: string[];
}
export interface InventoryCluster { name: string; moref: string; hosts: string[]; }
export interface InventoryDatacenter { name: string; moref: string; clusters: InventoryCluster[]; vms: InventoryVm[]; }
export interface InventoryResponse { datacenters: InventoryDatacenter[]; vm_count: number; }
export interface InventoryProgress { phase: "idle" | "connecting" | "preflight" | "done"; done: number; total: number; }

export interface RunnerStatus {
  online: boolean; last_seen: string | null;
  running: { job_id: string; round: string }[]; relays: RelayOut[];
  metrics: RelayMetrics | null;
}
// Charge de la VM relais, mesurée par le runner (débits : null au 1er pouls).
export interface RelayMetrics {
  cpu_count: number; cpu_percent: number | null;
  mem_total_mb: number; mem_used_mb: number;
  net_rx_bps: number | null; net_tx_bps: number | null;
  disk_read_iops: number | null; disk_write_iops: number | null;
  disk_read_bps: number | null; disk_write_bps: number | null;
  // absents d'un runner antérieur au 28/10/2026
  fs_total_mb?: number | null; fs_used_mb?: number | null;
}

export interface PlanReport {
  plan: { id: string; name: string; created_at: string; created_by: string | null };
  source: { name: string; url: string } | null;
  target: { name: string; url: string } | null;
  generated_at: string; generated_by: string;
  summary: { vms: number; migrated: number; in_progress: number; not_started: number };
  vms: {
    name: string; instance_uuid: string; datastore: string | null;
    disk_datastores?: PlanDiskMapping[];
    nics: { label: string; src_network: string; tgt_network_name: string | null; mac: string; keep_mac: boolean }[];
    job: null | {
      state: string; state_since: string; created_at: string; relay: string | null;
      tgt_vm_uri: string | null; cbt_reseed_count: number; errors: number;
      disks: { device_key: number; capacity_bytes: number; volume: string | null }[];
      rounds: { no: number; kind: string; status: string; started_at: string;
                ended_at: string | null; bytes: number | null }[];
      events: { at: string; level: string; message: string }[];
    };
  }[];
}

export type Role = "viewer" | "operator" | "admin";
export interface UserOut {
  id: string; email: string; role: Role; is_active: boolean; created_at: string | null;
}

export interface PlanVmIn { moref: string; instance_uuid: string; name: string; }
export interface PlanCreate { name: string; source_id: string; target_id?: string | null; vms: PlanVmIn[]; }
export interface PlanVmOut {
  id: string; src_vm_moref: string; src_instance_uuid: string; src_vm_name: string;
  tgt_datastore_urn: string | null; tgt_datastore_name: string | null;
  tgt_network_urn: string | null; tgt_network_name: string | null;
  nic_mappings: PlanNicMapping[];
  disk_mappings: PlanDiskMapping[];
}
// Un disque source et son datastore FusionCompute (null : datastore de la VM).
export interface PlanDiskMapping {
  device_key: number; label: string; capacity_bytes: number;
  tgt_datastore_urn: string | null; tgt_datastore_name: string | null;
}
export interface SourceDisk { device_key: number; label: string; capacity_bytes: number; }
// Une carte réseau source et son réseau FusionCompute (null : non recréée).
export interface PlanNicMapping {
  device_key: number; label: string; adapter: string; mac: string; src_network: string;
  tgt_network_urn: string | null; tgt_network_name: string | null;
  keep_mac: boolean;
}
export interface SourceNic {
  device_key: number; label: string; adapter: string; mac: string; network: string;
}
export interface SourceGuest { guest_id: string; guest_name: string; windows: boolean; }
export interface PlanAutoRequest {
  source_id: string; prefix: string; max_disks: number; max_capacity_gb: number;
  max_vms: number; pilot_size: number; group_by: PlanAutoGroup[]; dry_run: boolean;
}
export type PlanAutoGroup = "dc" | "os" | "power" | "prefix";
export interface PlanAutoAnalysis {
  vm_total: number; vm_migratable: number; vm_already_planned: number; vm_to_plan: number;
  disks_to_plan: number; capacity_gb_to_plan: number;
  by_os: Record<string, number>; by_dc: Record<string, number>; by_power: Record<string, number>;
  by_disks: Record<string, number>; prefixes: Record<string, number>;
  largest: { name: string; num_disks: number; disk_capacity_gb: number }[];
  over_max_disks: string[]; min_relay_rounds: number;
}
export interface PlanAutoPlan {
  name: string; disks: number; capacity_gb: number;
  vms: { moref: string; instance_uuid: string; name: string; num_disks: number;
         disk_capacity_gb: number; os: string; power_state: string }[];
}
export interface PlanAutoResponse {
  plans: PlanAutoPlan[]; excluded: { name: string; reason: string }[]; analysis: PlanAutoAnalysis;
  max_disks: number; max_capacity_gb: number; created: string[];
}
export interface PlanOut {
  id: string; name: string; source_id: string; target_id: string | null;
  created_at: string; vms: PlanVmOut[];
}
export interface PlanPreflightVm { instance_uuid: string; name: string; ok: boolean; findings: unknown[]; }
export interface PlanPreflightResponse { plan_id: string; vms: PlanPreflightVm[]; }

// -- ressources FusionCompute (cible — ARCHITECTURE.md §7.5) --------------
export interface FcDatastore {
  urn: string; name: string; status: string | null; storage_type: string | null;
  actual_capacity_gb: number | null; actual_free_gb: number | null;
}
export interface FcDatastoresResponse { datastores: FcDatastore[]; }

export interface FcNetwork {
  urn: string; name: string; dvswitch_urn: string; dvswitch_name: string;
  port_type: number | null; vlan_id: number | null; vlan_range: string | null;
}
export interface FcNetworksResponse { networks: FcNetwork[]; }

export interface PlanDeleteLogLine {
  t: string;
  level: "info" | "error";
  msg: string;
}

export interface PlanVmMappingUpdate {
  datastore_urn?: string | null; datastore_name?: string | null;
  network_urn?: string | null; network_name?: string | null;
  nics?: PlanNicMapping[];
  disks?: PlanDiskMapping[];
}

// -- relais et jobs (ARCHITECTURE.md §5/§7.1, ajoutés le 17/09/2026) ------
export interface RelayCreate {
  target_id: string; fc_vm_uri: string; agent_url: string; max_slots: number;
}
export interface RelayOut {
  id: string; target_id: string; fc_vm_uri: string; agent_url: string;
  max_slots: number; used_slots: number; status: string;
}
export interface RelayCapacity {
  relay_id: string; target_id: string; used: number | null; total: number;
  system: number | null; error: string | null;
}

export interface JobCreate { plan_vm_id: string; relay_id?: string | null; }

export interface JobDiskOut {
  id: string; device_key: number; unit_number: number; src_path: string;
  capacity_bytes: number; disk_mode: string;
  tgt_volume_uri: string | null; tgt_dev_path: string | null;
}
export interface SyncRoundOut {
  id: string; round_no: number; kind: "SEED" | "DELTA" | "FINAL";
  status: string; started_at: string; ended_at: string | null;
  bytes_planned: number | null; bytes_transferred: number | null;
}
export type JobState =
  | "CREATED" | "VALIDATING" | "PROVISIONING" | "SEEDING" | "SYNCED" | "SYNCING"
  | "PAUSED" | "CUTOVER_PENDING" | "QUIESCING" | "FINAL_DELTA" | "FINALIZING"
  | "CUTOVER_DONE" | "ROLLBACK" | "ROLLED_BACK" | "FAILED";

export interface JobOut {
  id: string; plan_id: string | null; source_id: string; target_id: string;
  relay_id: string | null; src_vm_moref: string; src_vm_name: string;
  src_instance_uuid: string; tgt_vm_uri: string | null; state: JobState;
  state_since: string; spec: Record<string, unknown>; cbt_reseed_count: number;
  delta_requested: boolean; delta_scheduled_at: string | null;
  delta_daily_time: string | null; delta_timezone: string | null;
  created_at: string; disks: JobDiskOut[]; rounds: SyncRoundOut[];
}

export interface JobLogEntryOut { id: string; at: string; level: string; message: string; }
export interface JobLogsOut { entries: JobLogEntryOut[]; }
