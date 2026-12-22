-- Sample data for local browser testing. Idempotent: wipes and re-seeds.
-- Covers: long, realistic names (hyphenated node, guest and storage names, a
-- long PBS host with a short display name: the guest table's layout is checked
-- with these), a yearly restore policy in WARNING,
-- a quarterly restore policy in WARNING, and several "never tested" criticals,
-- plus 31 days of backup events so the sparkline shows its whole 30 days.
TRUNCATE clusters, scheduled_jobs, conductor_route, conductor_datastore, conductor_namespace, conductor_pbs, conductor_decisions RESTART IDENTITY CASCADE;

INSERT INTO clusters (name, slug, api_url, enrollment_secret, registered_at, created_at,
                      last_pve_sync_at, last_pve_sync_ok, last_pve_sync_success_at)
VALUES ('pve-berlin', 'pve-berlin', 'https://pve.example:8006', 'secret', now(), now(),
        now(), true, now());

INSERT INTO nodes (cluster_id, name, status) VALUES
 (1, 'pve01-frankfurt', 'online'),
 (1, 'pve02-frankfurt', 'online'),
 (1, 'pve03-frankfurt', 'online'),
 (1, 'pve04-frankfurt', 'online'),
 (1, 'pve05-frankfurt', 'online'),
 (1, 'pve06-frankfurt', 'online');

INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind, last_backup_at) VALUES
 (1, 'pve01-frankfurt', 112,  'TS-APP1-ADM',           'daily', now() - interval '1 day'),
 (1, 'pve03-frankfurt', 113,  'optic-cm-ber',         'daily', now() - interval '6 hours'),
 (1, 'pve02-frankfurt', 1104, 'app01-frankfurt---HA', 'daily', now() - interval '5 hours'),
 (1, 'pve04-frankfurt', 1401, 'APP03',                'daily', now() - interval '5 hours'),
 (1, 'pve05-frankfurt', 1105, 'REF',                  'daily', now() - interval '4 hours'),
 (1, 'pve06-frankfurt', 1102, 'TMS01',                'daily', now() - interval '5 hours');

-- Disks (sizes like "200 GB ·3") and one HA-managed guest.
INSERT INTO vm_disks (vm_id, ordinal, dev, storage, size_bytes)
SELECT v.id, d.ordinal, d.dev, 'ceph-vm', d.gb::bigint * 1000000000
FROM vms v JOIN (VALUES (112, 0, 'scsi0', 100), (112, 1, 'scsi1', 60), (112, 2, 'scsi2', 40),
                        (113, 0, 'scsi0', 80), (1104, 0, 'scsi0', 500), (1104, 1, 'scsi1', 1500),
                        (1401, 0, 'scsi0', 60), (1105, 0, 'scsi0', 32), (1102, 0, 'scsi0', 120))
     AS d(vmid, ordinal, dev, gb) ON d.vmid = v.vmid;
UPDATE vms SET disk_bytes = (SELECT sum(size_bytes) FROM vm_disks WHERE vm_id = vms.id);
UPDATE vms SET ha = '{"state": "started", "placement": null, "nodes": []}'::jsonb WHERE vmid = 1104;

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

-- Topology: PVE backs up to pbs-frankfurt/nas-x1-volume1; that store is copied
-- locally to nas-x1-volume2 and pulled by the offsite PBS (long host name, short
-- display name "pbs-cologne") into namespace "frankfurt"; the offsite PBS pushes
-- to an unregistered PBS whose last run failed.
INSERT INTO pbs_connections (cluster_id, name, api_url, api_token_id, api_token_secret, fingerprint, namespace,
                             last_sync_at, last_sync_ok, created_at) VALUES
 (1, 'pbs-frankfurt', 'https://pbs-frankfurt:8007', 'x', 'y', 'AA:01', '', now(), true, now()),
 (1, 'pbs-cologne', 'https://pbs-cologne-main.int.example.de:8007', 'x', 'y', 'FF:02', 'frankfurt', now(), true, now());

-- One guest also backs up directly into the store that holds the pull copy
-- (a minor primary target that is a replica at the same time).
INSERT INTO pve_pbs_targets (cluster_id, storage_id, server, fingerprint, datastore, namespace) VALUES
 (1, 'pbs-frankfurt.nas-x1-volume1', 'pbs-frankfurt', 'aa:01', 'nas-x1-volume1', ''),
 (1, 'pbs-frankfurt.nas-x1-volume2', 'pbs-frankfurt', 'aa:01', 'nas-x1-volume2', '');
-- The cluster's storages (the conductor offers the ones that hold images as
-- fleecing storage): one local, one shared, one that only pve02-frankfurt can use,
-- one without images, and the two PBS storages.
INSERT INTO pve_storages (cluster_id, storage_id, type, content, nodes, shared, disabled) VALUES
 (1, 'local-zfs', 'zfspool', '{images,rootdir}', '{}', false, false),
 (1, 'ceph-vm', 'rbd', '{images}', '{}', true, false),
 (1, 'nfs-fleece', 'nfs', '{images,iso}', '{pve02-frankfurt}', false, false),
 (1, 'local', 'dir', '{iso,backup,vztmpl}', '{}', false, false),
 (1, 'pbs-frankfurt.nas-x1-volume1', 'pbs', '{backup}', '{}', false, false),
 (1, 'local-lvm', 'lvmthin', '{images,rootdir}', '{}', false, false),
 (1, 'pbs-frankfurt.nas-x1-volume2', 'pbs', '{backup}', '{}', false, false);
-- the pool behind a storage id, as PVE's storage list names it (shown beside the id in the fleecing selects)
UPDATE pve_storages SET backing = 'pve/data' WHERE cluster_id = 1 AND storage_id = 'local-lvm';
UPDATE pve_storages SET backing = 'rpool/data' WHERE cluster_id = 1 AND storage_id = 'local-zfs';
UPDATE backup_events SET storages = ARRAY['pbs-frankfurt.nas-x1-volume1'] WHERE started_at >= now() - interval '7 days';
UPDATE backup_events SET storages = ARRAY['pbs-frankfurt.nas-x1-volume1', 'pbs-frankfurt.nas-x1-volume2']
WHERE started_at >= now() - interval '7 days' AND vm_id = (SELECT id FROM vms WHERE vmid = 112);

INSERT INTO pbs_datastore_usage (pbs_id, store, total_bytes, used_bytes, avail_bytes, estimated_full_at, updated_at) VALUES
 (1, 'nas-x1-volume1', 71441000000000, 59296000000000, 12145000000000, now() + interval '195 days', now()),
 (1, 'nas-x1-volume2', 71441000000000, 7858000000000, 63583000000000, NULL, now()),
 (2, 'nas-off', 71441000000000, 54295000000000, 17146000000000, NULL, now()),
 (2, 'nas-offsite-cologne', 71441000000000, 12859000000000, 58582000000000, NULL, now());

INSERT INTO pbs_sync_jobs (pbs_id, job_id, direction, store, ns, remote_name, remote_host, remote_fingerprint,
                           remote_store, remote_ns, schedule, last_run_state, last_run_at, next_run_at) VALUES
 (1, 's-local-off', 'pull', 'nas-x1-volume2', '', '', '', '', 'nas-x1-volume1', '', 'daily', 'OK',
  now() - interval '3 hours', now() + interval '21 hours'),
 (2, 's-frankfurt', 'pull', 'nas-off', 'frankfurt', 'frankfurt', 'pbs-frankfurt.int.example.de', 'AA:01', 'nas-x1-volume1', '',
  'daily', 'OK', now() - interval '5 hours', now() + interval '19 hours'),
 (2, 's-offsite', 'push', 'nas-off', 'frankfurt', 'vault', 'backup.offsite.example.org', 'EE:99', 'vault', 'tenant',
  'sat 02:00', 'connection refused', now() - interval '4 days', now() + interval '2 days');

-- Scheduled jobs and PBS task history: one collision of each kind for the
-- cluster (GC with verify, prune during GC, three writers, a node in two passes).
INSERT INTO scheduled_jobs (owner_kind, owner_id, kind, job_id, store, ns, storage, node, schedule, enabled, vmids) VALUES
 ('cluster', 1, 'backup', 'backup-a', '', '', 'pbs-frankfurt.nas-x1-volume1', '', '21:00', true, ARRAY[112, 113, 1104]),
 ('cluster', 1, 'backup', 'backup-b', '', '', 'pbs-frankfurt.nas-x1-volume2', 'pve01-frankfurt', '23:30', true, ARRAY[112]),
 ('cluster', 1, 'backup', 'backup-c', '', '', 'pbs-frankfurt.nas-x1-volume1', '', '', false, ARRAY[1105]),
 ('pbs', 1, 'gc', 'gc-a', 'nas-x1-volume1', '', '', '', 'sat 03:00', true, '{}'),
 ('pbs', 1, 'verify', 'verify-a', 'nas-x1-volume1', '', '', '', 'sat 03:30', true, '{}'),
 ('pbs', 1, 'prune', 'prune-a', 'nas-x1-volume1', 'ns-a', '', '', 'daily', true, '{}'),
 ('pbs', 1, 'sync', 'sync-a', 'nas-x1-volume2', '', '', '', 'daily', true, '{}')
ON CONFLICT DO NOTHING;

-- PVE prunes by itself (task 9c's warning box): one PBS storage carries a retention, one backup job its own.
UPDATE pve_storages SET prune_backups = 'keep-daily=14,keep-last=3'
WHERE cluster_id = 1 AND storage_id = 'pbs-frankfurt.nas-x1-volume1';
UPDATE scheduled_jobs SET raw = '{"prune-backups": {"keep-weekly": "4"}}'::jsonb
WHERE owner_kind = 'cluster' AND owner_id = 1 AND job_id = 'backup-b';

-- One backup job with fleecing: the conductor box offers it as the default fleecing storage.
UPDATE scheduled_jobs SET raw = '{"fleecing": "enabled=1,storage=local-zfs"}'::jsonb
WHERE owner_kind = 'cluster' AND owner_id = 1 AND job_id = 'backup-a';

INSERT INTO pbs_task_history (pbs_id, upid, kind, store, ns, grp, started_at, ended_at, ok) VALUES
 (1, 'seed:gc-a', 'gc', 'nas-x1-volume1', '', '', date_trunc('hour', now()) - interval '30 hours', date_trunc('hour', now()) - interval '28 hours', true),
 (1, 'seed:verify-a', 'verify', 'nas-x1-volume1', '', '', date_trunc('hour', now()) - interval '29 hours', date_trunc('hour', now()) - interval '27 hours', true),
 (1, 'seed:prune-a', 'prune', 'nas-x1-volume1', '', 'vm/112', date_trunc('hour', now()) - interval '29 hours', date_trunc('hour', now()) - interval '29 hours' + interval '1 minute', true),
 (1, 'seed:w1', 'backup', 'nas-x1-volume1', '', 'vm/112', date_trunc('hour', now()) - interval '12 hours', date_trunc('hour', now()) - interval '11 hours', true),
 (1, 'seed:w2', 'backup', 'nas-x1-volume1', '', 'vm/113', date_trunc('hour', now()) - interval '12 hours', date_trunc('hour', now()) - interval '11 hours', true),
 (1, 'seed:w3', 'backup', 'nas-x1-volume1', '', 'vm/1104', date_trunc('hour', now()) - interval '12 hours', date_trunc('hour', now()) - interval '11 hours', true)
ON CONFLICT DO NOTHING;

-- Nodes of the three writers and a node's second pass to another storage.
UPDATE backup_events be SET started_at = date_trunc('hour', now()) - interval '12 hours',
       finished_at = date_trunc('hour', now()) - interval '11 hours', storages = ARRAY['pbs-frankfurt.nas-x1-volume1']
FROM vms v WHERE be.vm_id = v.id AND v.vmid IN (112, 113, 1104) AND be.started_at = (
  SELECT max(started_at) FROM backup_events WHERE vm_id = be.vm_id);
INSERT INTO backup_events (vm_id, started_at, finished_at, duration_seconds, size_bytes, encrypted, status, source, storages)
SELECT id, date_trunc('hour', now()) - interval '9 hours', date_trunc('hour', now()) - interval '8 hours', 3600, 5000000000,
       true, 'ok', 'pbs', ARRAY['pbs-frankfurt.nas-x1-volume2']
FROM vms WHERE vmid = 1401
ON CONFLICT DO NOTHING;

-- Backup conductor settings (dry run): a default target, one weekly guest
-- (1105), one "no backup" guest (1102), the guest with a conflict (112: its
-- jobs write daily to two storages) and one offsite route, used by 113.
INSERT INTO conductor_cluster (cluster_id, mode, default_storage, dry_run_since)
VALUES (1, 'dry_run', 'pbs-frankfurt.nas-x1-volume1', now() - interval '26 hours');
INSERT INTO conductor_route (src_host, src_store, src_ns, dst_host, dst_store, dst_ns, remote_name)
VALUES ('pbs-frankfurt', 'nas-x1-volume1', '', 'pbs-cologne-main.int.example.de', 'nas-off', 'frankfurt', 'frankfurt');
UPDATE vm_policies SET c_cadence = 'weekly' WHERE vm_id = (SELECT id FROM vms WHERE vmid = 1105);
UPDATE vm_policies SET c_backup = 'none' WHERE vm_id = (SELECT id FROM vms WHERE vmid = 1102);
UPDATE vm_policies SET c_offsite = 'route', c_route_id = (SELECT min(id) FROM conductor_route)
WHERE vm_id = (SELECT id FROM vms WHERE vmid = 113);
INSERT INTO conductor_datastore (pbs_host, store, mode, slow, dry_run_since) VALUES
 ('pbs-cologne-main.int.example.de', 'nas-off', 'dry_run', true, now() - interval '26 hours'),
 ('pbs-frankfurt', 'nas-x1-volume1', 'dry_run', false, now() - interval '26 hours');
INSERT INTO conductor_namespace (pbs_host, store, ns, retention_daily) VALUES
 ('pbs-frankfurt', 'nas-x1-volume1', '', '{"keep-daily": 14, "keep-monthly": 3}');
-- Inherited defaults: the PBS sets its GC interval, the retention of its weekly guests and of offsite
-- copies; the app default sets the verify re-check age. Everything else comes from the built-in constants.
INSERT INTO conductor_pbs (pbs_host, gc_interval_days, retention_weekly, retention_offsite) VALUES
 ('pbs-frankfurt', 5, '{"keep-weekly": 8, "keep-monthly": 3}', '{"keep-last": 6}');
DELETE FROM app_settings WHERE key LIKE 'conductor.%';
INSERT INTO app_settings (key, value) VALUES ('conductor.verify_recheck_days', '21');

-- Dry run: what the loop would have recorded in the last day, next to the real
-- tasks above (every kind; two backups and a sync running "now"; a verify
-- aborted for a backup; a virtual backup that overlaps the real one of vm/113 in
-- the same lane; a real verify still running and one that failed).
INSERT INTO pbs_task_history (pbs_id, upid, kind, store, ns, grp, started_at, ended_at, ok) VALUES
 (1, 'seed:verify-run', 'verify', 'nas-x1-volume1', '', 'vm/1401', now() - interval '40 minutes', NULL, NULL),
 (1, 'seed:verify-bad', 'verify', 'nas-x1-volume1', '', 'vm/1105', now() - interval '16 hours', now() - interval '15 hours 50 minutes', false),
 (1, 'seed:w4', 'backup', 'nas-x1-volume1', '', 'vm/1401', now() - interval '9 hours', now() - interval '8 hours 5 minutes', true),
 (1, 'seed:w5', 'backup', 'nas-x1-volume1', '', 'vm/1105', now() - interval '8 hours 50 minutes', now() - interval '8 hours 47 minutes', true),
 (2, 'seed:pull-a', 'sync', 'nas-off', 'frankfurt', '', now() - interval '5 hours', now() - interval '4 hours 20 minutes', true),
 (2, 'seed:gc-off', 'gc', 'nas-off', '', '', now() - interval '20 hours', now() - interval '18 hours 30 minutes', true)
ON CONFLICT DO NOTHING;

INSERT INTO conductor_decisions (id, decided_at, cluster_id, pbs_host, store, ns, grp, node, kind, reason,
                                 virtual_start, virtual_end, aborted_at, src_host, src_store, upid)
VALUES
 (1, now() - interval '12 hours 30 minutes', 1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/113', 'pve03-frankfurt', 'start_backup', 'due_daily',
    now() - interval '12 hours 30 minutes', now() - interval '11 hours 20 minutes', NULL, '', '', ''),
 (2, now() - interval '12 hours 30 minutes', 1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/112', 'pve01-frankfurt', 'start_backup', 'due_daily',
    now() - interval '12 hours 30 minutes', now() - interval '12 hours 5 minutes', NULL, '', '', ''),
 (3, now() - interval '9 hours', 1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1401', 'pve04-frankfurt', 'start_backup', 'retry',
    now() - interval '9 hours', now() - interval '8 hours 40 minutes', NULL, '', '', ''),
 (4, now() - interval '8 hours 50 minutes', 1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1105', 'pve05-frankfurt', 'start_backup', 'due_weekly',
    now() - interval '8 hours 50 minutes', now() - interval '8 hours 48 minutes', NULL, '', '', ''),
 (5, now() - interval '7 hours', 1, 'pbs-cologne-main.int.example.de', 'nas-off', 'frankfurt', 'vm/113', '', 'start_sync', '',
    now() - interval '7 hours', now() - interval '6 hours', NULL, 'pbs-frankfurt', 'nas-x1-volume1', ''),
 (6, now() - interval '6 hours 30 minutes', NULL, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/112', '', 'prune', '',
    now() - interval '6 hours 30 minutes', now() - interval '6 hours 30 minutes', NULL, '', '', ''),
 (7, now() - interval '26 hours', NULL, 'pbs-frankfurt', 'nas-x1-volume1', '', '', '', 'start_gc', '',
    now() - interval '26 hours', now() - interval '24 hours 40 minutes', NULL, '', '', ''),
 (8, now() - interval '3 hours', NULL, 'pbs-cologne-main.int.example.de', 'nas-off', 'frankfurt', 'vm/113', '', 'start_verify', '',
    now() - interval '3 hours', now() - interval '2 hours 40 minutes', now() - interval '2 hours 40 minutes', '', '', ''),
 (9, now() - interval '5 hours 30 minutes', NULL, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1104', '', 'start_verify', '',
    now() - interval '5 hours 30 minutes', now() - interval '4 hours 50 minutes', NULL, '', '', ''),
 (10, now() - interval '20 minutes', 1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1104', 'pve02-frankfurt', 'start_backup', 'due_daily',
    now() - interval '20 minutes', now() + interval '40 minutes', NULL, '', '', ''),
 (11, now() - interval '10 minutes', 1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1401', 'pve04-frankfurt', 'start_backup', 'due_daily',
    now() - interval '10 minutes', now() + interval '30 minutes', NULL, '', '', ''),
 (12, now() - interval '30 minutes', 1, 'pbs-cologne-main.int.example.de', 'nas-off', 'frankfurt', 'vm/1104', '', 'start_sync', 'unknown_estimate',
    now() - interval '30 minutes', now() + interval '30 minutes', NULL, 'pbs-frankfurt', 'nas-x1-volume1', '');
-- The abort of the verify: it names the virtual task it ended.
INSERT INTO conductor_decisions (id, decided_at, cluster_id, pbs_host, store, ns, grp, node, kind, reason,
                                 virtual_start, virtual_end, upid)
VALUES (13, now() - interval '2 hours 40 minutes', NULL, 'pbs-cologne-main.int.example.de', 'nas-off', 'frankfurt', 'vm/113', '', 'abort', 'backup_due',
        now() - interval '2 hours 40 minutes', now() - interval '2 hours 40 minutes', 'virtual:8');
-- A failed own verify with the excerpt of its task log (the Run tab opens it from the status cell), and its
-- decision row of the executor.
TRUNCATE conductor_tasks RESTART IDENTITY;
INSERT INTO conductor_tasks (id, pbs_host, store, ns, grp, kind, upid, started_at, ended_at, ok, detail,
                             pbs_connection_id, log_excerpt, group_snapshots)
VALUES (1, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1105', 'verify',
        'UPID:pbs-frankfurt:00001234:00005678:00000001:6749B000:verify_group:nas-x1-volume1:vm/1105:seed@pbs!t:',
        now() - interval '3 hours 20 minutes', now() - interval '3 hours 5 minutes', false,
        'verification failed - please check the log for details', 1,
        E'… 41 …\n'
        '2026-11-29T21:30:42+01:00:   verified 15600.43/55244.00 MiB in 65.98 seconds, speed 236.46/837.34 MiB/s (1 errors)\n'
        '2026-11-29T21:30:42+01:00: verify nas-x1-volume1:vm/1105/2026-11-10T18:00:06Z/drive-scsi4.img.fidx failed: chunks could not be verified\n'
        '2026-11-29T21:31:55+01:00: chunk 29dd7cdda6a68079b6e286b4bf6c1135f463a7374a72ecf7255eb8807042f44b was marked as corrupt\n'
        '… 12 …\n'
        '2026-11-29T21:34:05+01:00: verify nas-x1-volume1:vm/1105/2026-11-12T09:51:26Z - manifest load error: unable to load blob ''"/mnt/nas-x1-volume1/vm/1105/2026-11-12T09:51:26Z/index.json.blob"'' - No such file or directory (os error 2)\n'
        '2026-11-29T21:34:07+01:00: Failed to verify the following snapshots/groups:\n'
        '2026-11-29T21:34:07+01:00: \tvm/1105/2026-11-10T18:00:06Z\n'
        '2026-11-29T21:34:07+01:00: \tvm/1105/2026-11-12T09:51:26Z\n'
        '2026-11-29T21:34:07+01:00: TASK ERROR: verification failed - please check the log for details',
        '[1762798806, 1762941086]');
SELECT setval(pg_get_serial_sequence('conductor_tasks', 'id'), 100);
INSERT INTO conductor_decisions (id, decided_at, cluster_id, pbs_host, store, ns, grp, node, kind, reason,
                                 virtual_start, virtual_end, mode, task_id, upid)
VALUES (14, now() - interval '3 hours 20 minutes', NULL, 'pbs-frankfurt', 'nas-x1-volume1', '', 'vm/1105', '', 'start_verify', '',
        now() - interval '3 hours 20 minutes', now() - interval '3 hours 5 minutes', 'active', 1,
        'UPID:pbs-frankfurt:00001234:00005678:00000001:6749B000:verify_group:nas-x1-volume1:vm/1105:seed@pbs!t:');
UPDATE conductor_decisions SET ended = (virtual_end <= now());
SELECT setval(pg_get_serial_sequence('conductor_decisions', 'id'), 100);

-- A second cluster without any dry run (the start page shows cards with and without the dry-run line).
INSERT INTO clusters (name, slug, api_url, enrollment_secret, registered_at, created_at,
                      last_pve_sync_at, last_pve_sync_ok, last_pve_sync_success_at)
VALUES ('pve-bremen', 'pve-bremen', 'https://pve-bremen.example:8006', 'secret', now(), now(), now(), true, now());
INSERT INTO nodes (cluster_id, name, status) VALUES
 (2, 'pve01-bremen', 'online'),
 (2, 'pve02-bremen', 'online');
INSERT INTO vms (cluster_id, node_name, vmid, name, backup_kind, last_backup_at) VALUES
 (2, 'pve01-bremen', 201, 'fileserver-bremen', 'daily', now() - interval '5 hours'),
 (2, 'pve02-bremen', 202, 'print-bremen', 'daily', now() - interval '6 hours');

-- A maintenance window of pve-berlin starting in 3 hours (2 h): the band in the Run tab's timeline.
INSERT INTO conductor_maintenance (cluster_id, kind, start_at, duration_minutes, reason, created_by)
VALUES (1, 'once', date_trunc('minute', now()) + interval '3 hours', 120, 'Firmware update of the storage switches',
        'dev-seed');

-- What the nodes are built of and their guests are given (the tooltips at a node's row and tab and at a guest's name):
-- two generations of hosts, one guest pinned, one switched off, one container.
UPDATE nodes SET hw = '{"model": "AMD EPYC 9354 32-Core Processor", "sockets": 2, "cores": 64, "threads": 128, "memory_bytes": 1099511627776}'
 WHERE cluster_id = 1 AND name IN ('pve01-frankfurt', 'pve02-frankfurt', 'pve03-frankfurt');
UPDATE nodes SET hw = '{"model": "Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz", "sockets": 2, "cores": 64, "threads": 128, "memory_bytes": 549755813888}'
 WHERE cluster_id = 1 AND name IN ('pve04-frankfurt', 'pve05-frankfurt', 'pve06-frankfurt');
UPDATE vms SET running = TRUE, vcpus = 8, memory_bytes = 34359738368, hw = '{"sockets": 2, "cores": 4, "cpu": "x86-64-v2-AES", "balloon_mib": 16384}'
 WHERE cluster_id = 1;
UPDATE vms SET vcpus = 16, memory_bytes = 68719476736,
               hw = '{"sockets": 2, "cores": 8, "cpu": "host", "affinity": "0-15", "numa": true, "numa_nodes": 2, "numa_policy": "bind", "hugepages": "1024"}'
 WHERE cluster_id = 1 AND vmid = 112;
UPDATE vms SET running = FALSE WHERE cluster_id = 1 AND vmid = 113;
