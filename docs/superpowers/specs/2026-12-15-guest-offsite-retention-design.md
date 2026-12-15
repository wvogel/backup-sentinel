# Offsite retention per guest, and a mark for a guest's own retention

## Intent

An operator wants to set the retention of the offsite copy for a single guest, as they already can for the
backup target, and to see in the guest list at a glance which guests do not simply follow the datastore's
retention.

## Today

- `vm_policies.c_retention` is a guest's own retention. It applies to the guest's group at its backup target
  only (`observer._retention`); the offsite copy is always pruned by the offsite retention of the route's
  target namespace.
- The guest list shows nothing about a guest's own retention.
- A group that several guests claim (same VMID in two clusters, same namespace) with different retentions gets
  no retention: it is never pruned and fills the datastore silently.

## Goals

1. A guest's own offsite retention (`c_retention_offsite`), empty = the default of the offsite target.
2. A symbol in the guest list for every guest with a retention of its own, backup target and offsite
   separately, with the own values and the default in the tooltip.
3. A group shared by several guests is pruned and the duplication is shown.

Non-goals: offsite retention in the multi-selection dialog; any change to how a namespace default is edited.

Anti-goal: a group left unpruned without anyone seeing it.

## Approaches

- **A second column on `vm_policies` (`c_retention_offsite`), resolved through the same chain** - chosen. It
  mirrors `c_retention` in migration, model (`GuestPlan.retention_offsite_override`), observer, form and
  preview, so every reader of the one learns of the other.
- A retention row per (guest, route): more precise when a guest changes its route, but a second table and a
  second edit place for one value the operator thinks of as "this VM's offsite retention". Rejected.
- Overloading `c_retention` with a nested `{"backup": …, "offsite": …}`: no migration, but every reader of
  the column would have to learn both shapes. Rejected.

## Design

**Resolution.** For a guest's offsite group: the namespace's "do not prune" first (unchanged, it beats
everything); then the guest's own offsite retention, whole; then the chain as today (offsite retention of the
nearest pull root, PBS, app, built-in).

**Shared group (operator's decision).** When several guests claim one group, at the backup target or offsite,
the group is pruned by both rules, the stricter value winning: nothing may stay that fills the datastore
unseen. One PBS prune call takes one keep set, so the merged set is the smaller count per keep option, over
the options every rule has (an option only one rule has is dropped: the other rule keeps nothing by it).
Builder's call for the rare case of rules without a common option: the rule with the smaller sum of counts
is used whole (first by guest order on a tie). An invalid or unknown claim still gives no retention (fail closed). The duplication is reported whenever
it exists, also when the rules agree: a warning triangle in the guest list at both guests ("NAME vm/102
(cluster X) shares the group") and a readiness line.

**Form (single guest).** Under "Aufbewahrung" a second row "Offsite" with the same keep fields, posted as
`offsite.keep-*`. The default of the offsite target is shown in grey. The row is absent when the guest has no
offsite copy. Where the namespace is set to "do not prune", the row's fields are disabled and still show the
default in grey; the same for the backup row.

**Guest list.** A small retention symbol in the accent colour after the backup target when the guest has a
retention of its own there, and after the offsite target for the offsite one - also when the own values equal
the default (operator's decision: own values are marked as such). Tooltip: own values, then the default with
its place as "PBS | datastore | namespace". Compact form of the cell: a dot at the icon; the plan tooltip
carries the same lines.

**Preview / dry run.** The dry run and the takeover preview read the same resolved retention, so they show the
guest's offsite retention without a path of their own; the takeover's "guests with a retention of their own"
count includes offsite ones.

## Left to the builder

Symbol shape, i18n keys, where exactly the readiness line goes, test layout (`tests/test_conductor_*.py`).
