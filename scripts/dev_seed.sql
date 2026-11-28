-- Sample data for local browser testing. Idempotent: wipes and re-seeds.
-- Covers: long node names (wrap testing), a yearly restore policy in WARNING,
-- a quarterly restore policy in WARNING, and several "never tested" criticals,
-- plus 31 days of backup events so the sparkline shows its whole 30 days.
TRUNCATE clusters, scheduled_jobs, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs RESTART IDENTITY CASCADE;

INSERT INTO clusters (name, slug, api_url, enrollment_secret, registered_at, created_at,
                      last_pve_sync_at, last_pve_sync_ok, last_pve_sync_success_at)
VALUES ('pve-berlin', 'pve-berlin', 'https://pve.example:8006', 'secret', now(), now(),
        now(), true, now());

INSERT INTO nodes (cluster_id, name, status) VALUES
 (1, 'pve1-berlin', 'online'),
 (1, 'pve2-berlin', 'online'),
 (1, 'pve3-berlin', 'online');

INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind, last_backup_at) VALUES
 (1, 'pve1-berlin', 112,  'fw1-berlin', 'daily', now() - interval '1 day'),
 (1, 'pve3-berlin', 113,  'fw2-berlin', 'daily', now() - interval '6 hours'),
 (1, 'pve2-berlin', 1104, 'APP02',    'daily', now() - interval '5 hours'),
 (1, 'pve3-berlin', 1401, 'APP03',    'daily', now() - interval '5 hours'),
 (1, 'pve2-berlin', 1105, 'REF',      'daily', now() - interval '4 hours'),
 (1, 'pve3-berlin', 1102, 'TMS01',    'daily', now() - interval '5 hours');

-- vmid 113 -> yearly (365d), vmid 1104 -> quarterly (90d), rest -> default
INSERT INTO vm_policies (vm_id, owner_name, criticality, restore_interval_days, restore_required, rpo_hours, notes)
SELECT id, 'IT', 'high',
       CASE vmid WHEN 113 THEN 365 WHEN 1104 THEN 90 ELSE NULL END,
       true, 24, ''
FROM vms;

-- yearly tested 340d ago -> within 30d warn lead -> WARNING
INSERT INTO restore_tests (vm_id, tested_at, result, recovery_type, duration_minutes, created_at)
SELECT id, current_date - 340, 'passed', 'full', 2, now() FROM vms WHERE vmid = 113;
-- quarterly tested 80d ago -> within 14d warn lead -> WARNING
INSERT INTO restore_tests (vm_id, tested_at, result, recovery_type, duration_minutes, created_at)
SELECT id, current_date - 80, 'passed', 'full', 5, now() FROM vms WHERE vmid = 1104;

-- 31 days of OK backup events per VM for the sparkline
INSERT INTO backup_events (vm_id, started_at, finished_at, duration_seconds, size_bytes, encrypted, status, source)
SELECT v.id, now() - (g || ' days')::interval, now() - (g || ' days')::interval + interval '20 min',
       1200, 5000000000, true, 'ok', 'pbs'
FROM vms v, generate_series(0, 30) g;

-- Containers next to VMs (guest type icons).
UPDATE vms SET guest_type = 'lxc' WHERE vmid IN (1105, 1102);

-- Topology: PVE backs up to pbs-berlin/nas-b1; nas-b1 is copied locally to
-- nas-off and pulled by pbs-hamburg into namespace "berlin"; pbs-hamburg pushes
-- to an unregistered offsite PBS whose last run failed.
INSERT INTO pbs_connections (cluster_id, name, api_url, api_token_id, api_token_secret, fingerprint, namespace,
                             last_sync_at, last_sync_ok, created_at) VALUES
 (1, 'pbs-berlin', 'https://pbs-berlin:8007', 'x', 'y', 'AA:01', '', now(), true, now()),
 (1, 'pbs-hamburg',   'https://pbs-hamburg:8007',   'x', 'y', 'FF:02', 'berlin', now(), true, now());

-- One guest also backs up directly into the store that holds the pull copy
-- (a minor primary target that is a replica at the same time).
INSERT INTO pve_pbs_targets (cluster_id, storage_id, server, fingerprint, datastore, namespace) VALUES
 (1, 'pbs-berlin', 'pbs-berlin', 'aa:01', 'nas-b1', ''),
 (1, 'pbs-side', 'pbs-hamburg', 'ff:02', 'nas-pve-hamburg', 'berlin');
-- The cluster's storages (the conductor offers the ones that hold images as
-- fleecing storage): one local, one shared, one that only pve2-berlin can use,
-- one without images, and the two PBS storages.
INSERT INTO pve_storages (cluster_id, storage_id, type, content, nodes, shared, disabled) VALUES
 (1, 'local-zfs', 'zfspool', '{images,rootdir}', '{}', false, false),
 (1, 'ceph-vm', 'rbd', '{images}', '{}', true, false),
 (1, 'nfs-fleece', 'nfs', '{images,iso}', '{pve2-berlin}', false, false),
 (1, 'local', 'dir', '{iso,backup,vztmpl}', '{}', false, false),
 (1, 'pbs-berlin', 'pbs', '{backup}', '{}', false, false),
 (1, 'pbs-side', 'pbs', '{backup}', '{}', false, false);
UPDATE backup_events SET storages = ARRAY['pbs-berlin'] WHERE started_at >= now() - interval '7 days';
UPDATE backup_events SET storages = ARRAY['pbs-berlin', 'pbs-side']
WHERE started_at >= now() - interval '7 days' AND vm_id = (SELECT id FROM vms WHERE vmid = 112);

INSERT INTO pbs_datastore_usage (pbs_id, store, total_bytes, used_bytes, avail_bytes, estimated_full_at, updated_at) VALUES
 (1, 'nas-b1', 71441000000000, 59296000000000, 12145000000000, now() + interval '195 days', now()),
 (1, 'nas-off', 71441000000000, 7858000000000, 63583000000000, NULL, now()),
 (2, 'nas-pve-hamburg', 71441000000000, 54295000000000, 17146000000000, NULL, now()),
 (2, 'nas-offsite-hamburg', 71441000000000, 12859000000000, 58582000000000, NULL, now());

INSERT INTO pbs_sync_jobs (pbs_id, job_id, direction, store, ns, remote_name, remote_host, remote_fingerprint,
                           remote_store, remote_ns, schedule, last_run_state, last_run_at, next_run_at) VALUES
 (1, 's-local-off', 'pull', 'nas-off', '', '', '', '', 'nas-b1', '', 'daily', 'OK',
  now() - interval '3 hours', now() + interval '21 hours'),
 (2, 's-berlin', 'pull', 'nas-pve-hamburg', 'berlin', 'berlin', 'pbs-berlin.int.example.de', 'AA:01', 'nas-b1', '',
  'daily', 'OK', now() - interval '5 hours', now() + interval '19 hours'),
 (2, 's-offsite', 'push', 'nas-pve-hamburg', 'berlin', 'vault', 'backup.offsite.example.org', 'EE:99', 'vault', 'tenant',
  'sat 02:00', 'connection refused', now() - interval '4 days', now() + interval '2 days');

-- Scheduled jobs and PBS task history: one collision of each kind for the
-- cluster (GC with verify, prune during GC, three writers, a node in two passes).
INSERT INTO scheduled_jobs (owner_kind, owner_id, kind, job_id, store, ns, storage, node, schedule, enabled, vmids) VALUES
 ('cluster', 1, 'backup', 'backup-a', '', '', 'pbs-berlin', '', '21:00', true, ARRAY[112, 113, 1104]),
 ('cluster', 1, 'backup', 'backup-b', '', '', 'pbs-side', 'pve1-berlin', '23:30', true, ARRAY[112]),
 ('cluster', 1, 'backup', 'backup-c', '', '', 'pbs-berlin', '', '', false, ARRAY[1105]),
 ('pbs', 1, 'gc', 'gc-a', 'nas-b1', '', '', '', 'sat 03:00', true, '{}'),
 ('pbs', 1, 'verify', 'verify-a', 'nas-b1', '', '', '', 'sat 03:30', true, '{}'),
 ('pbs', 1, 'prune', 'prune-a', 'nas-b1', 'ns-a', '', '', 'daily', true, '{}'),
 ('pbs', 1, 'sync', 'sync-a', 'nas-off', '', '', '', 'daily', true, '{}')
ON CONFLICT DO NOTHING;

-- One backup job with fleecing: the conductor box offers it as the default fleecing storage.
UPDATE scheduled_jobs SET raw = '{"fleecing": "enabled=1,storage=local-zfs"}'::jsonb
WHERE owner_kind = 'cluster' AND owner_id = 1 AND job_id = 'backup-a';

INSERT INTO pbs_task_history (pbs_id, upid, kind, store, ns, grp, started_at, ended_at, ok) VALUES
 (1, 'seed:gc-a', 'gc', 'nas-b1', '', '', date_trunc('hour', now()) - interval '30 hours', date_trunc('hour', now()) - interval '28 hours', true),
 (1, 'seed:verify-a', 'verify', 'nas-b1', '', '', date_trunc('hour', now()) - interval '29 hours', date_trunc('hour', now()) - interval '27 hours', true),
 (1, 'seed:prune-a', 'prune', 'nas-b1', '', 'vm/112', date_trunc('hour', now()) - interval '29 hours', date_trunc('hour', now()) - interval '29 hours' + interval '1 minute', true),
 (1, 'seed:w1', 'backup', 'nas-b1', '', 'vm/112', date_trunc('hour', now()) - interval '12 hours', date_trunc('hour', now()) - interval '11 hours', true),
 (1, 'seed:w2', 'backup', 'nas-b1', '', 'vm/113', date_trunc('hour', now()) - interval '12 hours', date_trunc('hour', now()) - interval '11 hours', true),
 (1, 'seed:w3', 'backup', 'nas-b1', '', 'vm/1104', date_trunc('hour', now()) - interval '12 hours', date_trunc('hour', now()) - interval '11 hours', true)
ON CONFLICT DO NOTHING;

-- Nodes of the three writers and a node's second pass to another storage.
UPDATE backup_events be SET started_at = date_trunc('hour', now()) - interval '12 hours',
       finished_at = date_trunc('hour', now()) - interval '11 hours', storages = ARRAY['pbs-berlin']
FROM vms v WHERE be.vm_id = v.id AND v.vmid IN (112, 113, 1104) AND be.started_at = (
  SELECT max(started_at) FROM backup_events WHERE vm_id = be.vm_id);
INSERT INTO backup_events (vm_id, started_at, finished_at, duration_seconds, size_bytes, encrypted, status, source, storages)
SELECT id, date_trunc('hour', now()) - interval '9 hours', date_trunc('hour', now()) - interval '8 hours', 3600, 5000000000,
       true, 'ok', 'pbs', ARRAY['pbs-side']
FROM vms WHERE vmid = 1401
ON CONFLICT DO NOTHING;

-- Backup conductor settings (dry run): a default target, one weekly guest
-- (1105), one "no backup" guest (1102), the guest with a conflict (112: its
-- jobs write daily to two storages) and one offsite route, used by 113.
INSERT INTO conductor_cluster (cluster_id, mode, default_storage) VALUES (1, 'dry_run', 'pbs-berlin');
INSERT INTO conductor_route (src_host, src_store, src_ns, dst_host, dst_store, dst_ns, remote_name)
VALUES ('pbs-berlin', 'nas-b1', '', 'pbs-hamburg', 'nas-pve-hamburg', 'berlin', 'berlin');
UPDATE vm_policies SET c_cadence = 'weekly' WHERE vm_id = (SELECT id FROM vms WHERE vmid = 1105);
UPDATE vm_policies SET c_backup = 'none' WHERE vm_id = (SELECT id FROM vms WHERE vmid = 1102);
UPDATE vm_policies SET c_offsite = 'route', c_route_id = (SELECT min(id) FROM conductor_route)
WHERE vm_id = (SELECT id FROM vms WHERE vmid = 113);
INSERT INTO conductor_datastore (pbs_host, store, mode, slow) VALUES ('pbs-hamburg', 'nas-pve-hamburg', 'dry_run', true);
INSERT INTO conductor_namespace (pbs_host, store, ns, retention_daily) VALUES
 ('pbs-berlin', 'nas-b1', '', '{"keep-daily": 14, "keep-monthly": 3}');
