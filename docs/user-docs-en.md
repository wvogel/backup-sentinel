# Backup Sentinel -- User Documentation

![Overview](screenshot-overview.png)

## Table of Contents

1. [Dashboard](#dashboard)
2. [Cluster Detail Page](#cluster-detail-page)
3. [Reports](#reports)
4. [Notifications](#notifications)
5. [Settings](#settings)
6. [Theme & Language](#theme--language)

---

## Dashboard

The dashboard (`/`) provides a high-level overview of all monitored Proxmox clusters.

### Restore Tests

At the top, one box titled *Restore tests* (the whole box links to `/restore`). On the right, six tiles as wide as the cluster rows' tiles:

- **Queue** -- Restore tests waiting in the queue.
- **Coverage** -- Share of VMs that need restore tests and have a valid one (also when it expires soon), whole percent, truncated. Green (>= 80 %), yellow (>= 50 %), red (< 50 %).
- **Tested** -- VMs with a restore test out of those that need one (e.g. "12/83").
- **Due** -- VMs whose restore-test interval has expired or is about to.
- **Critical** -- VMs whose restore test is well overdue.
- **This month** -- Restore tests recorded in the current calendar month.

Below on the left, the running restore with the same ring and details as on `/restore` (VM, phase, data read, throughput, expected finish, disk bar with progress), updated live; while the guest boots and its reachability is checked, a countdown with a bar runs down the probe window (first delay plus timeout) until the test gives up; with nothing running, the queue state. On the right, the restore server's RAM and storage rings.

At the bottom, *Recovery evidence* lists the latest restore tests as a table: VM, start, end, duration, status and the checks the automated probe ran (ICMP, ARP, each TCP port; green = passed on at least one of the guest's IPs). Manually documented tests show their date and "documented manually". The duration's tooltip shows where the time went (preparation, backup check, helper container, restore with throughput, network adjustment, booting, reachability check). *Booting* runs from the start command until the first green check (ICMP, ARP or a port); after that, *reachability check* counts. If no check turns green, booting shows "–" — how fast the guest booted is unknown then, not that it failed to boot; all the time from the start then counts as *reachability check*. Runs resumed after an application update get the breakdown too: every phase change is stored with its time, and the time during the restart counts towards the phase in progress.

### Cluster Rows

Below, one row per cluster, all of the same height:

- The cluster **name**, under it the **sync symbols**: a server symbol for PVE and a database symbol per PBS. Their color shows how current the data is: green = last sync succeeded and at most two sync intervals ago (one missed run is fine), yellow = older or the latest attempt failed, red = no successful sync for over 24 hours or the last PBS sync failed, grey = PBS never synced. One shared tooltip gives PVE's state, last successful sync and, if any, "error state since", and each PBS's last sync and its result.
- Next to the name, what is **running right now**: "1 backup", "2 backups", "1 replication" with a turning symbol (tooltip: the VMs, or source → target). Short of room they move next to the symbols; the row does not grow.
- On the right the **tiles**: nodes, VMs, critical, warnings, encrypted, restore due. "Restore due" counts VMs whose restore test is overdue or has never run — not the heads-up "due in N d". Tiles that need attention have a colored border. With a quorum device (QDevice) the nodes tile shows a small "+Q" next to the count (tooltip: state and QNetd host); it turns yellow when the QDevice is not connected.

Click a cluster row to navigate to the cluster detail page.

---

## Cluster Detail Page

The cluster detail page (`/clusters/<slug>`) provides a deep dive into a single Proxmox cluster.

![Cluster detail page](screenshot-cluster.png)

### Sync Status

At the top, the hero section shows:

- **Sync button** -- Trigger an immediate re-sync of the cluster.
- **Sync status** -- In the diagram (see *Backup targets and replication*) the cluster's server symbol (PVE) and each PBS's database symbol are colored as on the overview; the tooltip gives state and last sync. Without a diagram the symbols sit in the header.
- **Sync log** -- Clicking a sync symbol opens the log in a window over the page, scrolled to the end. The copy symbol at the top right copies the whole log (a tick confirms it); ×, Esc or a click beside it close it. While a sync runs, the window shows its live log. The same window shows a restore test's note.

### Scheduled Jobs

While the cluster is not switched to active, the *Scheduled jobs* box in the *Jobs* tab lists every scheduled job: the cluster's PVE backup jobs (with the number of guests each covers) and, per PBS in the diagram, its sync, prune, verify and garbage collection (GC) jobs. A job that is switched off is marked *disabled*; an empty schedule shows a dash. Once the cluster is active its former jobs are switched off and no longer listed; the tab *Operation* then has the box *Emergency jobs* with the jobs Backup Sentinel creates and keeps pushing on (they only fire when Backup Sentinel fails): the emergency backup jobs in PVE, the emergency prune jobs and the emergency sync jobs of the cluster's offsite routes.

*Collisions of the last 7 days* names where jobs really overlapped, newest first (the first 20, the rest behind *Show all*): GC and verify at the same time, a prune started during a GC, more nodes writing to one datastore at once than it should take, or a node that ran in two passes to different targets. Times are local.

### Tabs

The page has up to seven tabs (five while the cluster is active) below the heading and the stat tiles, built like the tabs of the settings page:

- *Overview*: the diagram *Backup targets and replication*, the alert about unencrypted guests and the guest table.
- *Run*: what is happening – one slim row with the switches (*Pause …*, *Stop …*: left for all clusters, right – while active – for this one only) and the box *Activity* or *Dry run* with the timeline and the decisions. Who may not change the settings sees the mode here as one line.
- *Maintenance* (admins only): the cluster's maintenance windows; while a maintenance holds, the maintenance line with *Extend by* and *End maintenance* is on top, and a wrench marks the tab.
- *Settings* (admins only): the box *Run* with mode, times, hourly window and defaults, in it *Retention*, the proposal from the jobs and the conflicts.
- *Readiness* (not while active): the checklist *Readiness* (admins), *PVE prunes by itself* (admins and operators; viewers see one line as on the start page) and *No longer in PVE*.
- *Jobs* (not while active): *Scheduled jobs* with the *collisions of the last 7 days*.
- *Operation* (last): the box *Active operation* with *Switch to active …* or *Hand back …*. While the cluster is active it also holds what otherwise has tabs of its own: *Emergency jobs*, *PVE prunes by itself*, *No longer in PVE* and, last, the checklist *Readiness*. A "!" on the tab means: the box *Active operation* has open points, PVE prunes by itself, or (admins) a readiness check is not met. After a hand-back, *Readiness* and *Jobs* are tabs again. **No way back …** (admins, with a confirmation) settles that Backup Sentinel conducts the cluster for good: *Hand back …*, the box *Active operation* and the *Readiness* checklist go, the tab is then called *Emergency jobs* (open points of the active operation are then in the *Run* tab), and the tab's "!" appears only when an emergency job is missing or no longer pushed forward, PVE prunes by itself or the active operation has open points. A note of the checklist never sets the "!".

A tab with nothing in it for this cluster and your role is not shown. The tab is in the address (`#overview`, `#run`, `#run-maintenance`, `#run-settings`, `#run-readiness`, `#run-jobs`, `#run-ops`), so a link or a reload opens the same tab, and saving a form returns to the tab it came from. A link to a box (`#dryrun`, `#readiness`, `#pve-prune`, `#gone-guests`) opens its tab and scrolls to the box. A small dot on the *Settings* tab means it needs attention: the proposal from the jobs has open guests or conflicts (admins). A “!” on the *Readiness* tab means: PVE prunes by itself. Restore tests have no tab here; they are documented and listed in the Restore area (`/restore`).

### Run (settings for the backup conductor)

The *conductor* is meant to start backups, sync, prune, GC and verify itself instead of leaving that to scheduled jobs. Today it can do so for **prune, GC and verify of a datastore an admin switched to *active*** (see *Active operation* below), for the **backups of a cluster** switched to *active* and for the **pulls of an offsite route** switched to *active*; for everything else admins only say what they want. The settings sit where you see the things:

- **The *Run* box** (admins only, in the *Settings* tab): mode (*off* or *dry run*), daily start (default 18:30), night end (7:00), the weekday of weekly guests (Friday), default target, default offsite and default fleecing. All three defaults are choices of what exists: the target of the PBS storages of the cluster, the offsite of the routes known for the cluster (shown as `source → destination`; the routes are derived from the pull sync jobs at every sync, so they exist without taking anything over), the fleecing of *off* and the storages that hold guest images (not PBS, not disabled); where a storage id stands for a pool of another name (LVM-thin, LVM, ZFS, Ceph), the pool follows it, e.g. `local-lvm | pve/data`. If no route could be derived, the select shows *none* and says that no pull sync job from a datastore of this cluster to a registered PBS was found. *Fleecing per node* below the fields is closed while no node differs; with a select per node (*default (= …)*, *off* or a storage the node can use) you set where one node should differ. As long as the cluster has no settings of its own stored, the selects show what the existing jobs imply (the target, offsite and fleecing most guests and jobs use) with the note *prefilled from the existing jobs – not saved yet*; nothing is written until you save. *Take over from jobs* reads the existing PVE backup jobs and PBS prune and sync jobs and fills in the defaults that are not set yet (target, offsite, fleecing, and fleecing of a node whose jobs differ), each guest's target, cadence and offsite, the offsite routes and the namespaces' retention, but only for guests without a conflict and without settings of their own. Guests whose jobs write to several targets stay untouched; they are listed as *conflicts* in the box, and *decide* opens that guest's dialog in the *Overview* tab.
- **The guest table:** the *Backup → Offsite* column shows what applies to the guest: target (storage), *weekly* only for a weekly cadence, then `→ PBS/datastore[/namespace]` of the offsite target (the PBS under the name the diagram shows, the host when it has none), or *no backup*. Grey means the guest only follows the default. A warning sign marks a conflict, a target that is missing or not a backup storage of the cluster, and a duplicate VM ID (a guest of another cluster with the same ID backs up or copies into the same namespace; the tooltip names it). For admins **the cell is a button**: a click (or Enter/Space on the focused cell) expands the guest's row, scrolls to the *Backup settings* box and focuses its first field. The box is also there when you expand a row as usual, in front of the *Backup history*, and shows the guest's stored values (other roles see them as one line, without fields): target (*default (= name)*, *no backup* or a PBS storage), offsite (*default (= route)*, *none* or a route), cadence (*daily*, *weekly*; *automatic (detected: daily|weekly)* follows what Backup Sentinel detects from the backup jobs and is selected while no fixed expectation is set; saving then pins nothing, and only a change of the cadence or of *no backup* changes the expected backup kind. Guests set to weekly or *no backup* in v3.34/v3.35 or at the old field keep that), fleecing (*default*, *off* or a storage) and the own retention in two rows: *Retention* for the backup target and *Retention offsite* for the offsite copy (only for guests with an offsite copy). For each row: all fields empty means the default (at the backup target the namespace's retention for this guest's cadence, offsite the offsite retention of the namespace the route copies into), shown in grey. Once one field is filled only the entered values apply to that row, nothing is shown in grey and empty fields keep nothing. Where the namespace is set to *do not prune*, the row's fields are locked and show in grey what would apply otherwise. **A retention of the guest's own is marked in the column:** a small clock symbol behind the backup target or behind the offsite target (in the column's symbol form at the lower right of the symbol); the tooltip names the own values and the default they replace. The symbol is shown also when the own values equal the default. Admins also get a checkbox per row on the left (and one in the header for all visible rows); with a selection a bar appears under the table: *Set target…*, *Set offsite…*, *Set cadence…*, *No backup* and *More…* (fleecing, left unchanged by default, and own retention). The bar applies to exactly the selected guests and sends only what you chose. A hint above the table says so while the conductor is in use. Others see the column (read-only, without checkboxes) only while the mode is not *off*. The cadence and *no backup* count for monitoring (expected backup kind, warnings, the *w* marker) and for the conductor alike; the former *Backup frequency* field is gone, earlier choices were carried over. The bar's dialog stays for several guests. When the window is too narrow for the 30-day trend, the column first shrinks to an icon (its tooltip says the whole plan, the warning sign stays, a click still shows the settings). The column shows in full only when the whole table fits on one line without any wrapping (the full form has two lines at most and never wraps inside one). After the icon the table gets denser (thinner bars, less space between cells), then the date of the last backup is stacked on two lines and only then do columns wrap (all rows then have the same height; VM and node names never break at a hyphen, only the markers such as *w* and *HA* drop to a second line together), then the column is hidden, and the trend is shortened last. If even that does not fit, the table scrolls horizontally. A route reads the same everywhere: `PBS/datastore[/namespace] → PBS/datastore[/namespace]`.
- **Offsite sync running:** while a guest's snapshot is being copied offsite (a sync job of the pulling PBS), its row in the *Backup → Offsite* column shows, in blue, the arrow with a flowing stroke and the text *Offsite sync running* (in the icon form only the arrow; the tooltip and screen readers name the snapshot, volume *k of n* and the job's progress in %). This is not a running backup (teal, filled row) and can show at the same time. In the expanded row the *Volumes* box shows per volume *offsite ✓* (copied, tooltip with size and rate), *offsite running* or *offsite pending*, with a line above it naming the start, the snapshot and the target. The only source is the sync job's task log (read-only, at most every 20 s per job); there is no percentage inside one volume. Volumes left out of backups (`backup=0`) are not listed as pending. When another cluster backs up the same group into the same namespace, the marker shows on both and the volumes show only what the log says. The display updates with the poll of the running backups, without a reload; every role sees it.
- **A datastore in the diagram:** admins see a small gear beside the name of a datastore on a registered PBS. Its window sets: *Slow datastore (only 1 heavy task at a time)* (exception since v4.16.0: a verify and exactly one pull run side by side there, so that a verify running for days does not hold the offsite pulls back), GC interval (1 to 30 days), *Verify new snapshots every … days* (1 to 90, default 5), verify re-check (1 to 365 days), *Verify: read threads* (1 to 32, since v4.27.0; empty = 1 on a slow datastore, else the PBS's own setting; only for a PBS from 4.1 on, locked otherwise; a rule of thumb behind the *?*: SSD or NVMe RAID 4–8, HDD RAID of 6 disks or more 2–4, few or busy HDDs 1; applies from the next verify on, a running one is left alone), the mode and, for each namespace that backups or a pull sync write to, the retention (daily and weekly; empty fields mean the default). Below are the offsite routes at this datastore with their windows (weekday and time from/to, as many as you like), the start of the weekly cycle (default Friday 18:00) and a limit such as `50MiB`. Backup Sentinel does not verify a group's new snapshots after every backup but every five days in one verify (that reads far less than verifying five times), and plans anew every day: while a cluster backing up into the datastore is inside its night window and still has guests due there, no new verify starts; once the night's backups are through, the longest due verify starts first, then only what is expected to end before the next night. A verify is never aborted for a backup: if it takes longer it runs on beside the backups, over two days if need be; on a slow datastore one backup writes at a time meanwhile instead of two. Offsite copies can thereby be up to five days older than the newest backup (only verified snapshots are copied). Only guests that could start now count (node online, not in maintenance, no pause before a retry).
- **Inherited defaults (app → PBS → datastore/namespace → guest).** A field left empty inherits from the level above and shows the inherited value in grey; the tooltip (mouse over the field) says where it comes from: *from PBS <name>*, *app default (Settings → Run)* or *built-in default*. A stored value that equals the inherited one is still a stored value (shown normally, not grey). The chain applies to retention (guest → namespace → PBS → app → built-in; the retention of a guest or namespace replaces the inherited one whole; a guest's offsite copy has a chain of its own: the guest's own offsite retention → the namespace the route copies into → PBS → app → built-in), to GC interval and verify re-check age (datastore → PBS → app → built-in), to the start time, night end and weekday of a cluster, to the windows and weekly cycle of a route and to the pulls per direction of a PBS (each → app → built-in). The built-in values: daily *keep-daily 30 + keep-monthly 6*, weekly *keep-weekly 5 + keep-monthly 6*, offsite copies *keep-last 4*, GC every 7 days, verify after 30 days, start 18:30, night end 7:00, Friday, the default windows (Friday evening until Monday morning, Monday to Thursday 18:30 to 7:00 each), weekly cycle from Friday 18:00, one pull per direction.
- **Settings → tab *Run*** (admins only): the app defaults in four boxes, each saved on its own and with *reset to built-in default*: *Retention* (daily guests, weekly guests, offsite copies; an empty row means the built-in default), *Maintenance* (GC interval, verify new snapshots every … days, verify re-check age), *Daily routine* (daily start, night end, weekday of weekly guests) and *Sync* (windows, weekly cycle, pulls per direction). The fields are prefilled with today's values; a value that equals the built-in one and was not stored before is not stored (it keeps counting as the built-in default). Every change appears in the change log.
- **Gear at the PBS** (admins, only at registered PBS boxes of the diagram): the window *Run – <PBS name>* sets what all datastores of this PBS inherit unless they set their own: concurrent pulls per PBS (in, and out) and per link (one source PBS into this PBS; several sources then share the target's places), GC interval, verify new snapshots every … days, verify re-check age and the retention of daily guests, weekly guests and offsite copies. Empty fields inherit the app default (grey).
- **Retention in the cluster's *Settings* tab** (admins): below the defaults of the cluster box the box *Retention* has a grid for each namespace the cluster's guests back up into (rows *Daily guests* and *Weekly guests*, the header once, labelled *PBS | datastore[ | namespace]*) and one for each namespace an offsite route of the cluster copies into (one row *Offsite copies*, labelled *Offsite: PBS | datastore[ | namespace]*). They are the same rows and the same grid as in the datastore's window; saving returns to the tab. A namespace a sync writes into has the offsite retention for all guests there (it is stored in both columns of the namespace).

Routes and datastores belong to no cluster: changing them from one cluster applies in every cluster whose diagram shows them.

### Dry run (what the conductor would do)

Set *Mode* to *dry run* in the *Run* box (for the cluster) or in a datastore's window (the gear in the diagram). From then on Backup Sentinel plans every minute as if it were in charge and writes down what it **would** start. **Nothing is started, stopped or changed anywhere**: your scheduled jobs run as before, and the dry run only looks at what is going on (it reads, it never writes). The box *Dry run* in the *Run* tab, below the status line and the box *Active operation*, shows it to everybody who may see the cluster. A cluster in dry run also shows a muted line on the start page in its card (*Dry run: Backup Sentinel would now be running 2 backups and 1 sync.*); the card opens the cluster page, where the dry run is in the *Run* tab; the *Backup* area in the navigation carries a small ring while any dry run is on.

- **The headline** says what Backup Sentinel would be running right now (*Backup Sentinel would now be running 2 backups and 1 sync.* or *At the moment Backup Sentinel would not start anything.*) and since when the dry run records. Where Backup Sentinel conducts, it says what runs right now (*1 verify is running right now.*). The **?** in the box heading explains the bars; in *Active operation* the **?** beside *Active* says since when and what it means, the one beside *Hand back …* what handing back does. The cluster's own *Pause …* and *Stop …* open the same dialogs as the status line. In *Latest decisions* the kind and the status of a row are symbols (tooltip: the word); only rows that need words (failed, aborted, not started) carry them.
- **The timeline** shows the last 24 hours and the next 12 hours, time running left to right with a tick every 3 hours in local time, the date at midnight and a red line for *now*. There is one lane per node of the cluster and one per datastore of its diagram (named *PBS | datastore*, a slow datastore is marked). Each lane has two rows: *Jobs today* in filled bars shows what your scheduled jobs really did (a backup, a sync, a verify, a garbage collection, a prune as a thin tick), *Backup Sentinel* in hatched bars shows what Backup Sentinel would have started at that moment, in the colour of the kind. A bar that ends with a red cut is a task Backup Sentinel would have aborted. A red filled bar is a task that failed. A backup of Backup Sentinel is drawn on the node and on the datastore; a sync on its target and, when the diagram shows it, its source. Hover a bar or tab to it for the tooltip: the guest, what, from when to when and how long (for Backup Sentinel's bars *estimated*, as no run exists) and **why** Backup Sentinel would start it, as a sentence.
- **Colours and marks of the timeline:** each kind has a colour of its own (backup blue, sync orange, verify teal, garbage collection yellow, prune as a tick); red always means *failed*. Since v4 Backup Sentinel runs the tasks: what Backup Sentinel started itself is a plain filled bar without a mark. Only the exception is marked: a task that Backup Sentinel did **not** start although Backup Sentinel runs that kind there (prune, GC and verify on an active datastore, backups of the guests of an active cluster, syncs into a datastore whose routes are all active) is drawn in hard horizontal lines in the colour of its kind instead of a fill, its tooltip starts with *Not started by Backup Sentinel*, and the list of runs says *foreign* beside it. What is running right now carries a hatch that moves (it stands still where the system asks for reduced motion). A task of another cluster on a datastore both use (its guest belongs to another cluster, or the pull comes from a datastore outside this diagram) is drawn as a solid outline without a fill. On lanes Backup Sentinel does not run (dry run or off) the bars of the scheduled jobs stay filled (legend *filled: scheduled jobs*, only when there are such lanes). A faded bar is an own task that was aborted or whose outcome is unknown; *×n* on a tick folds n identical runs within one hour. A lane's name carries a chip for the exception only: *dry run* (the datastore is in dry run, in a box that also shows active ones), *dry run off*, *slow*.
- **Span and zoom:** above the timeline, *6 h*, *24 h* or *all* (the whole 36 hours) picks the visible span, *−* and *+* zoom step by step; *6 h*, *24 h* and the first zoom-in put *now* in the middle. Ctrl (⌘) + mouse wheel or a pinch on the trackpad zooms around the spot under the pointer; the wheel alone scrolls the page as usual. Drag with the mouse button held to pan the timeline sideways, on a touch screen with a finger (there is no two-finger zoom there). The lane names and row captions stay in place while panning. Zoom and span survive the refresh every minute and switching tabs; the browser remembers the zoom level.
- **The table** under the timeline lists, newest first, what Backup Sentinel decided and the real tasks no decision stands for (scheduled jobs, tasks started by hand) in one list: the status as a symbol in front, then *Time* (from – to once the task has ended), *Action* (the kind as a symbol in its colour, the guest) and *Place*. Words stand at the end of the row only where they say something (why it was not started, why it failed) and the rest is in its hover. An abort has no row of its own: the aborted task carries the abort symbol, its hover says *Abort sent* and why (for example *End of the sync window*). 20 rows on a page, *Back* and *Next* turn the pages (since v4.28.4 every row of the period shown, so the filter leaves nothing out). Since v4.28.1 the column heads *Action* and *Place* are the filter: a click opens the list – the actions with checkbox, symbol and text, the table's places with a checkbox (for a sync both source and target count); several can be chosen in each, nothing chosen means all. A funnel at the head shows that something is chosen there. The filter covers all pages, the page count is taken anew, and it is kept in the browser per cluster – also after the page is reloaded.
- **Notes** above the chart say what is missing: that no decision has been made yet (the first round runs within a minute after switching on), that a PBS cannot be read (its datastores are not planned until it can: *no right to list its tasks* means the token lacks the right *Sys.Audit*, see the admin guide), that a node's or the cluster's running backups cannot be read, that the verify state of a datastore was not read yet (after the next sync), that only datastores are planned because the cluster itself is off, or that prune, GC and verify on the datastores in dry run are only planned (with an active cluster). That Backup Sentinel runs something is the normal case and is not stated separately.

The dry run compares with reality as it goes: what it would have started is counted as done for its own next decision (so it does not decide the same backup every minute) until the real data shows the same or something else. It is therefore a good picture of *when* Backup Sentinel would act, not a promise of the exact result later.

### Readiness (what is missing for the dry run and for active operation)

Admins see the box *Readiness* at the top of the *Readiness* tab (while the cluster is active: at the bottom of the tab *Operation*). It looks (read-only) at PVE and PBS for what is ready and what is missing, and shows it as a list. Each row has a mark with a word (*Ready*, *Missing*, *Unknown*), a title, what was found and, for *Missing*, what to do. A line on top reads like *Dry run: 5 of 6 ready · Active operation: 2 of 6 ready*.

- **For the dry run:** is every PBS reachable, may its token see all tasks (otherwise the dry run does not plan its datastores), can the running backups of every online node be read, does every guest have a target or *no backup*, are the cluster and its datastores in dry run, and is the snapshots' verify state listed (waiting for the next sync).
- **For active operation:** versions (PVE from 8.2, PBS from 3.4), the tokens' rights (every missing right is named with its path; on a PBS the bootstrap script's conductor mode grants the role needed on the datastores named), PBS storages with a keep limit (they would make single backups fail), per offsite route the remote and the owner of the backup groups in the target (a fact, not a defect: Backup Sentinel's own pulls run as the group's owner), and how many jobs still run through PVE/PBS (normal today; they are disabled when switching). New: *Foreign duties on the datastores* names, per datastore in dry run or active, the enabled prune and verify jobs with a schedule and the GC schedule that do not carry Backup Sentinel's mark "backup-sentinel" in their comment. In dry run this is information only (*It has to go before active operation.*); once a datastore is active the row is *Missing* (Backup Sentinel and the job would both work); the fix is to switch the job or GC schedule off on the PBS. Information rows do not count in the summary "N of M ready".

The list is loaded when the *Readiness* tab opens, not stored and reused for a minute, so the *Readiness* tab carries no marker for missing items (while the cluster is active the list is fetched once in the background, and a check that is not met puts a "!" on the tab *Operation*); *Check again* asks the servers once more. *Unknown* means that exactly that request was not answered (the reason is shown); the rest of the list stays valid.

### Active operation (what Backup Sentinel does by itself, and how to read it)

**Opt-in; start with one cluster, datastore or route you can restore from.** For a datastore that an admin has switched to *active* (in its window, the gear in the diagram, after a checklist), Backup Sentinel itself runs **prune, garbage collection and verify**; the scheduled jobs of that datastore are switched off meanwhile and can be switched on again (*Hand back*). The datastore's switch starts **no** backups and no syncs (those follow a cluster's and a route's own switch); Backup Sentinel never deletes a snapshot or a group by name, never aborts a garbage collection or a task it did not start, and does nothing on a datastore that is not active. Nothing changes for you until an admin activates a datastore.

- **The status line** (top of the *Run* tab, on the start page while a switch is set or a datastore is active, and in *Settings → Run*) says *Running*, *Paused until …* or *Stopped since …* (and by whom). *Paused*: nothing new starts, what runs finishes. *Stopped*: nothing new starts, Backup Sentinel's own running verifies are aborted, a running garbage collection is not. Admins have the buttons *Pause …*, *Stop …* and *Continue*; for everybody else the line is information. The *Backup* item in the navigation carries a small marker while Backup Sentinel is working, paused or stopped. The global pause and stop apply to everything Backup Sentinel conducts; an active cluster also has its own.
- **The maintenance light** (the badge at each PBS box) shows whether you may restart or maintain the PBS now. Admins can *Prepare for maintenance* there: nothing new starts on that PBS (neither as source nor target of a sync) until the time is up (default 2 hours) or someone chooses *Continue*; what runs finishes, and the dialog says when the PBS is probably free.
- **The table** of the box *Run* (*Dry run* while only dry run is on) says what Backup Sentinel decided and, where it matters, why: *Prune after a new snapshot.*, *A garbage collection runs on the datastore: no prune now.* A sentence that says something was held back (*No PBS registration with a token for this host: not started.*, *The PBS refused this for lack of rights within the last hour: held back.*) means Backup Sentinel wanted to act and could not yet; the sentence names why.
- **Why something failed.** When a task Backup Sentinel started (verify, garbage collection, pull, backup) ends with an error, its row shows the first line of the task log that names the reason instead of only PBS's summary (*failed – verify …/drive-scsi4.img.fidx failed: chunks could not be verified* instead of *verification failed - please check the log for details*). A click on the status opens an excerpt of the log: the error lines and the last lines, left-out stretches as *… n lines left out …*. Admins read the last 2000 lines live from the PBS or PVE with *Whole log*; when the PBS no longer has the log or does not answer, the box says so and the excerpt stays. The same in the folding list *Scheduled jobs of the last 24 hours*. An opened excerpt stays open across the refresh every minute.
- **A failed verify is not repeated blindly.** When Backup Sentinel's last verify of a group failed, Backup Sentinel starts the next one only once the group has changed: a new snapshot, a removed snapshot, or someone verified a snapshot of the group after it. Until then the notes above the timeline say *Verify of vm/… on … not started: the last verify of this group failed; nothing has changed since.* (This holds across a restart of Backup Sentinel.) Once a new backup has come, its verify does not wait for the datastore's cadence (*verify every … days*): only a verified newer backup clears the failure.
- **A datastore's state.** Behind a datastore's name stands *Verify n %*: the share of this cluster's groups there that need no verify right now (by the same rule Backup Sentinel plans with; a whole number, truncated). Right after the backups a lower value is normal. The chip turns yellow only when a group's verify is more than two days overdue, red when a verification failed and no newer snapshot of the group has been verified since (after that the group counts by the normal rule again; the failed snapshot is verified again after seven days and is open again then); the tooltip names the open groups with the guest's name and since when. *⚠ GC* appears only when the last successful garbage collection is two intervals old (red from three). A GC that failed once or was aborted is no warning: Backup Sentinel starts it again by itself as soon as the datastore is free. Without a known successful run there is no warning. When the GC last ran and when the next one starts at the earliest is said, since v4.29.0, by the tooltip of the datastore in the diagram: *Last GC* with its date, below it *Next GC: … at the earliest* (the interval after the last successful run, the back-off after a failed one), *due, starts once the datastore is idle*, *after the interrupted pull, … at the latest* or *GC running*. The next GC is named only where Backup Sentinel starts it itself (datastore active).
- **An estimate in the timeline.** After a task Backup Sentinel started that is still running, the timeline draws dashed how long it will probably still take (from *now* to the estimated end; the tooltip says *≈ until …*). A verify and a first sync are guessed from the size (the datastore's pace, the share of the PBS's line), otherwise the last run's duration applies; when the task runs longer, the tooltip says so. A sync only runs inside its route's window: the estimate counts those hours only, and the timeline draws the rest only where the window is open (it ends at the window's end and goes on in the next window). The tooltip of a running sync names what the end is counted from: the total time and its source (the size at which share of the line, the last pull, or the guess from the start), what has run already (also in runs aborted at a window's end), how many volumes are still open and how many are at the target already, and the rest by time and by volumes. In a resumed pull the pace comes from the volumes the earlier runs transferred whole, as long as this run has not fetched one whole itself. Another pull into the same target or out of the same source shares the line only for as long as it still needs itself (a pull the other way shares nothing: the line is symmetric); the tooltip names how many there are and what they add. Runs that are not Backup Sentinel's have no estimate.
- **Backups on a datastore.** In a datastore's lane the backups of each node are on a line of their own (the nodes by name, below everything else); the tooltip names the node.
- **Guest names on shared datastores.** When a verify, prune or backup on a datastore of this diagram belongs to another cluster's guest, the tooltip names that guest and its cluster (*Verify: name vm/101 · cluster*). The evidence is the namespace only that one cluster writes into, never the bare number. The same holds everywhere else: a group (vm/101) is never shown without its guest's name where it is known – in the tooltips of running verifies in the diagram, in a PBS's maintenance light, in the readiness lists, in an offsite route's checklist, in the box *Active operation* and in the notifications. Only a group that belongs to no known guest stays without a name.
- **A verify waits for tonight's backup.** If the verify of a group would still be running when the group's next backup (or, on an offsite datastore, its next pull) comes, Backup Sentinel starts it only after that write: one verify then checks the old and the new snapshot together instead of reading nearly the same data twice. The notes above the timeline then carry one line per reason with the count, such as *3 verifies wait for tonight's backup* (or *… for the offsite pull*); hovering it names the groups per datastore. A verify that is finished well before the backup is not held, nor one whose backup is not coming (an hourly guest, a paused or stopped cluster, a maintenance window, a failed backup waiting for its retry); and it never waits longer than the night window, at most 12 hours.
- **Protected snapshots follow offsite.** A snapshot that is protected on the backup target gets protected on its offsite copy too (a sync does not carry the flag); a protected snapshot without an offsite copy is listed under *Readiness* and notified once.
- **What is not pruned:** Backup Sentinel does not prune the backups of a guest without a backup target (no backup, template, target unknown) in the namespaces its cluster backs up into and their offsite copies; a namespace created later is not pruned until an admin sets its retention.
- **Duplicate VM ID:** when two guests of different clusters with the same VM ID back up (or copy) into the same namespace, both write one group. Backup Sentinel prunes it all the same, by both rules with the stricter value: per field the smaller one, and only fields both rules have (without a common field the rule that keeps less applies). Both guests carry a warning sign in the guest table, and the tab *Readiness* names the duplicate as a note. To resolve it, give one of the guests a namespace of its own as the target, or change its VM ID.
- **If Backup Sentinel is not running,** an emergency prune job per namespace on the PBS prunes once, 7 days after Backup Sentinel's last sign of life, with the most generous retention that applies there; Backup Sentinel moves it forward every day while it runs.
- **Notifications** come for a failed garbage collection, a corrupt snapshot found by Backup Sentinel's verify, a verify that ended with an error or had no effect, a garbage collection that is overdue, an emergency prune job that ran or is not being pushed, and a protected snapshot without an offsite copy. Every failed verify of Backup Sentinel's is announced exactly once: as *Corrupt snapshot* when PBS marks a snapshot of the group failed by exactly this verify, else as *Verify failed*. Notifications of failed tasks carry up to five error lines of the log under *From the task log:*.

How an admin sets it up, with the rights it needs, is in the admin guide, *Active operation per datastore*.

**Offsite routes (opt-in):** a route has a switch of its own, *Off / Dry-Run / Active* (in the datastore's window). While it is active, Backup Sentinel pulls each guest of the route once per cycle itself, inside the windows, through sync jobs of its own without schedule (`bs-pull-…`); the route's old sync jobs have no schedule then, and an emergency sync job (`bs-esync-…`) fires once if Backup Sentinel fails. In the timeline own pulls show on the offsite datastore's lane as solid bars with an *S*. Details: admin guide, *Pulling offsite routes itself*.

### Cadence "every N hours" (hourly backups in the day)

Important guests can be backed up more often in the day. To set it up (admins only): expand the guest's row (or select several guests and *Set cadence…*), choose **every N hours (daytime)** as *Cadence*, the **interval** (every 1 to 12 hours) and whether the guest is **also backed up at night** (default: yes). The daytime window is the whole cluster's: *Hourly from* / *Hourly until* in the *Run* box on the *Settings* tab (default 07:00–19:00). The guest's (or its namespace's) retention must keep **hourly** snapshots (keep-hourly) – otherwise the form refuses the cadence.

What it does: Backup Sentinel backs the guest up from the window start at the chosen interval (07:00, 09:00, … with "every 2 h"), only inside the window and only when the cluster is active. What it does not do: a missed run is not caught up (the next one counts) and not reported – only when no run succeeded all day does a notification come. Offsite copies are not pulled hourly, the emergency backup jobs back the guest up daily, and monitoring still expects a daily backup. The night line on the *Run* tab counts the night only; below it stands *In the day: X of Y hourly runs backed up, Z failed.*

**Needs attention:** when Backup Sentinel's backup of a guest failed twice in one night or PVE refused its start, the guest carries the red mark *needs attention* in the table. An admin acknowledges it with *Seen* in the expanded row.

### Maintenance windows

A maintenance window is a **planned pause of one cluster with a reason**, one-time (date and time) or weekly (weekday and time), 15 minutes to 7 days long. Creating, changing, deleting and ending one early is for those who may pause the cluster: admins. The box *Maintenance windows* is on its own tab *Maintenance* (after *Run*); the explanation is behind the *?* at its heading. In it: the list of windows (next time, kind – *one-time* or *weekly Tue 22:00* –, duration, reason, who), per window *Edit* and *Delete* (with a confirmation), below it *Add maintenance window* with a duration of 1 h, 2 h, 4 h, 8 h or *custom …* (hours and minutes). Times are in the app's time zone; a weekly window follows local time across the clock change too (a start in the skipped hour moves to the next valid time, the repeated hour counts once, the duration is real time). Past one-time windows are folded under *Past* and deleted 90 days after their end.

What it does: while a window runs, Backup Sentinel starts **no backup** of this cluster (hourly ones included) and **no offsite pull** of its guests – as with the pause. What runs finishes, nothing is aborted. Prune, garbage collection and verify on the datastores go on, and the emergency backup jobs keep being pushed (they do not fire during maintenance). Afterwards Backup Sentinel starts the backups that are due while the night window is still open, else in the next night; the dry run plans nothing into a window either. Overlapping windows count as one maintenance.

How you see it: the *Run* tab says *Maintenance until 01:00 – firmware update* with *Extend by + 30 min / + 1 h / + 2 h* (extends only the current occurrence, can be clicked repeatedly, at most 7 days in all; a weekly window has its normal duration again next week) and the button *End maintenance* (it ends only the current occurrence, a weekly window comes again next week; a pause or stop set by hand stays, and a stop wins in the line). The same line is on top of the *Maintenance* tab. When a backup of the cluster is still running, *Still running: backup of … since …* stands below. In the timeline the maintenance is a hatched band (in the time axis and behind the node lanes; tooltip *Maintenance: reason · from–until*); on the start page and in the cluster page's header one wrench per maintenance window follows the cluster's name: grey for a planned one (one-time or weekly; the tooltip names time, duration and reason), in the shield's colour and moving while it holds. For admins a click leads to that window's edit form on the *Maintenance* tab. A backup that did not run because of maintenance is **not an alarm**: no "backup missed" for a night a window fell into, none for an hourly guest whose runs all lay in a window; the night line names the guest with *Maintenance until …: reason*. Creating, changing, deleting and ending are in the change log and in the report's appendix on the conductor's work (without the reason).

### Stat Tiles

Interactive stat tiles show node count, VM count, critical/warning counts, encryption percentage and restore-due count. Click a tile to filter the VM table below to matching rows only (from another tab it switches to *Overview* first).

### Unencrypted Backups Alert

If any VMs have unencrypted backups, a collapsible warning section lists the affected VMs with their last unencrypted backup date.

### VM Table

The main table lists every VM in the cluster with sortable columns:

| Column         | Description                                                |
|----------------|------------------------------------------------------------|
| 🖥 / 📦         | Guest icon: monitor = VM, box = container. The colour is the status: green = all fine and at least 2 backup locations, blue = fine but a single backup location (information, not a problem), yellow = warning, red = critical (worst of backup age and verify); greyed out = VM deleted. The tooltip lists the reasons |
| HA             | The guest is managed by PVE HA. Outlined when it may only run on certain nodes (or never on some). The tooltip shows the HA state and nodes, e.g. "May only run on: pve1 (2), pve2" (number = priority); taken from node-affinity rules (PVE 9) or the HA group (older PVE) |
| TPL            | The guest is a PVE template: does not run, used for cloning. Shown quietly greyed out |
| VM             | Guest name; a small **w** or **–** marks weekly backups or "no backup expected" |
| Node           | The Proxmox node the VM runs on                           |
| VMID           | Proxmox VM ID                                             |
| Last Backup    | Timestamp of the most recent backup; running backups show their progress in the row |
| 30 Days        | One bar per day (green = OK, orange = since deleted, red = failed, grey = no backup). In a narrow window the chart shows fewer days instead of thinner bars; the header then states how many |
| Protection     | Source (PBS/local), number of servers holding a backup (**×2**; current = 7 days, 9 with a weekly sync job; where an active route of Backup Sentinel pulls, back to the start of the previous weekly cycle and two days before it - a copy whose turn has not come yet in the cycle that just began is not stale) and verify state (**✓**/**?**/**✗**). Outlined only when all is well; coloured on warning/error |
| Restore Test   | "due in N d", **open** (never tested), "N d overdue" or "–" (no test required). The tooltip shows the last test |

Rows are striped. **Clicking a row** (marked by the ▶ before the VM name) opens its details below: the VM's settings, the history of the last 30 days with one bar per day (size, duration, throughput, reused data) and its latest 10 restore tests — automated runs with every outcome (also cancelled or error) with trigger, duration (phases in the tooltip), checks and log, plus manually documented tests. Close them with **Collapse**, a click on free space in the details, or another click on the row.

**Node filter bar** -- Buttons above the table let you filter VMs by node. **Problems (n)** at the end shows only VMs with a problem: backup critical or warning, restore test critically overdue, or verify failed or not verified for over 30 days. A VM never tested ("open") alone does not count; n is the number of such VMs.

**Sorting** -- Click any column header to sort ascending/descending.

**Backup cadence** -- In the *Backup settings* box in a VM's details (click the row) you can override the auto-detected cadence (daily / weekly; *no backup* at the target). It counts for monitoring and the conductor alike.

**GC now (garbage collection on request)** -- The dialog of a datastore Backup Sentinel conducts (active; the gear at the datastore in the diagram) has the box *Garbage collection* with the last GC, the earliest next one and the button **GC now** (admins) – meant for a datastore that is filling up. The click makes the GC due at once instead of waiting for the interval and changes nothing else: it starts as soon as the datastore is idle (no backup, sync, verify, restore test or prune), still waits for an interrupted pull into this datastore and for the back-off after a failed GC; stop, pause and PBS maintenance hold it as usual. The box shows what the request waits for (✕ takes it back); it expires after 24 hours. A running GC is never aborted. A GC frees only what no snapshot needs any more and what the PBS has not touched for a good 24 hours: shortly after the last GC another one gains little.

**Back up now (backup on request)** -- In a guest's details (click on its row), in clusters whose backups Backup Sentinel conducts (active), the box *Backup* has the button **Back up now** (admins) – meant for the backup before an update. The dialog asks: **now** or **tonight** (outside the night window only; inside it the question is dropped), for how long the snapshot stays **protected** (days, preset 7, or *no protection*) and for an optional **comment**. The backup is queued: Backup Sentinel starts it ahead of every other backup that is due, as soon as the rules of the run allow it (one backup per node, slots at the datastore, stop, pause, maintenance, a locked guest) – "now" skips the night window only. The box shows what a request waits for (✕ withdraws it while nothing runs) and then the result: date, comment and "protected until …". The protection is the PBS's *protected* flag: prune leaves the snapshot alone; Backup Sentinel removes the flag itself after the chosen time, on the offsite copy as well (**End protection** ends it at once). The comment is the second line of the snapshot's notes on the PBS. A backup during the day is usually "local only" for the offsite copy: the pull fetches the newest snapshot only. A request "now" expires after 24 hours, one for the night with the end of the night window; a failed or expired backup on request is notified and not repeated by itself. In the table the guest carries a small clock (waiting) or a triangle (running) meanwhile.

**Restore-test due dates** -- The Restore Test column warns ahead of the test interval expiring. The lead time scales with the interval: **yearly** intervals warn **1 month** early, **quarterly** (or shorter) ones **2 weeks** early. Once the interval has elapsed the entry turns red ("N d overdue"). The tooltip shows the last run's result with its date and, separately, the last valid test (passed, limited or documented manually) — only that one resets the due date, a cancelled or failed run does not. The symbols from left: **clock** = automated restore test on (blue) or off (grey), then the cadence, the dot for the latest result (the last run or the last valid test, whichever is newer; a cancelled run does not count for it), and on the right the **circular arrow** for the live state — still while the VM waits in the queue, spinning while its restore runs. On the far right, a **stopwatch with +** marks a custom timeout for the VM; its tooltip gives the minutes.

**Restore interval** -- In a VM's details a picker sets how often a VM must be tested: **90 d**, **180 d** (default), **365 d** or **none**. Weekly backups use at least 365 days. A VM never tested so far is **open**: it counts as due, but not as critically overdue. The *Document restore test* form accepts several VMs at once (Ctrl/⌘), e.g. for a full restore drill.

**Second copy and verify** -- The pill in the Protection column shows on how many servers backups of the guest are stored (e.g. **×2**) and the PBS verify state: **✓** verified, **?** not verified for over 30 days, **✗** verify failed. Green = at least 2 servers with a current copy and verified; yellow = a second copy is stale (its sync stopped); blue = a single server and verified (fine, just no second copy); yellow = not verified; red = verify failed (also sent as a notification). A failed verify counts until a later backup has verified OK; a newer backup that is not verified yet is not enough, because it shares most chunks with the failed one. A PBS counts as one server even if PVE knows it under another storage name, by IP or without a fingerprint (e.g. with an ACME certificate): Backup Sentinel matches the PVE storage to the registered PBS connection (fingerprint, host name, short name or resolved IP) and lists server names in the tooltip. A copy counts as current when its latest backup is at most 7 days old; 9 days when a weekly sync job feeds that server (a week between copies plus the backup's day and a margin). An older copy still counts towards **×N**, but the pill turns yellow until 2 servers are current again. The tooltip shows each server's latest copy and marks too old ones as "stale". A backup still being synced or written counts as a copy only once it is finished (PBS knows its size only at the end); until then it is not offered for a restore test either. Target namespaces of sync jobs copying this cluster's backups are read automatically.

**Backup targets and replication** -- On the right of the cluster header a diagram shows where the backups go: from the cluster (PVE) to the datastores PVE backs up to directly (per the PBS storages in the PVE config), and from there through the PBS sync jobs on to their copies (pull, push and local syncs; dashed line, blue = last run OK, yellow = with warnings, red = failed, grey = never run). Direct connections are broad pipes with a filled arrowhead in the direction of the data, replications are made of blocks; lines running the long way around are thin. At rest the pipes are dimmed and still. While a backup or sync runs, its pipe lights up, for a backup chevrons (›) travel through the pipe into the arrowhead (the line to the storages the guest's backup jobs write to), for a replication its blocks move with a soft light streak running through. All animations keep time with the clock: the refresh every 30 seconds or a page reload does not restart them, they run on seamlessly. "PVE · n VMs" counts only direct backups per PVE's backup jobs (selection by VMIDs, all with excludes, pool, node); copies a sync job pulls into the same datastore do not count. A storage configured in PVE but used by no backup job gets no PVE line. Next to it, "Sync · n VMs" on a datastore that sync jobs copy into shows how many guests of this cluster have a current copy lying there, not counting those backed up there directly (as of the last sync). Current means as in the protection column: at most 7 days old, 9 for weekly sync jobs. Guests with only older copies there — the sync no longer brings them — follow in yellow as "n stale"; the tooltip lists them with the date of their latest copy. A running sync shows a small turning ring with its progress in its own line under the target datastore (from the PBS task log, refreshed every 30 seconds); several syncs into the same datastore each get their line and ring, one under the other. "Running since" is in the ring's tooltip. Once the sync finishes, the line shows the tick and "just finished" again. Between two boxes there is always exactly one horizontal connection, however many datastores or jobs lie between them; it shows the most telling state (running before failed, warning, OK). A PBS can be the primary target for one datastore and hold a copy in another; two PBS backing up each other get arrows both ways. Copies are followed per namespace, so a datastore holding several clusters' copies shows only this cluster's. The sync status is the symbol before the cluster name (PVE) and before each PBS name (colors as on the overview); the tooltip shows state and time, a click opens the sync log. The diagram is precomputed on every sync so the page loads fast. Each copy shows its source (with namespace, if set) and last run, the tooltip adds schedule, namespaces and next run. PBS not registered in Backup Sentinel are drawn dashed with their name from the remote config and without usage.

**Garbage collection and verify** -- While a PBS runs a garbage collection or a verification, its symbol moves (in the diagram and on the overview): the top disc turns during a garbage collection, a line scans through the symbol during a verify, and an arc per running kind circles it. The datastore concerned gets a thin progress ring around its usage ring – solid for verify, dashed for garbage collection, in two colours of their own. The tooltip gives start and running time, the progress as PBS logs it (verify: percentage and finished out of all groups, plus the group being checked; garbage collection: phase and percentage, while marking also the index files), and how long the last run took. The expected end of a verify is extrapolated and rough: PBS counts groups, not data, and skips recently verified snapshots. The end of a garbage collection is extrapolated from the times in its log: while sweeping (phase 2) from that phase's pace, which is even; while marking (phase 1) from the pace so far plus the time the last run's sweep took – rough, as index files differ in size, and without an earlier run there is no estimate yet. The same (phase, percentage, extrapolated end) is on the bar of the running garbage collection in the *Run* tab. The bar of a running pull of Backup Sentinel's names the disk being pulled and since when, and for each disk that is through its size and rate. There is no percentage within a disk: PBS logs only the start and the end of each disk of a pull. Only the datastores in the cluster's diagram count, the ones holding its backups or copies of them; what the PBS does on other datastores is not shown. Shown are verification jobs, manually started verifications (datastore, namespace, group, snapshot) and garbage collections, not prune jobs. The PBS are asked only while a page is open and visible (every 30 s, each PBS once at most); a tab in the background, or no open page, sends no request to them. Where several clusters share a datastore, each cluster shows only the verifications of its own namespaces (since v4.17.0); a garbage collection is shown by all of them, as it works on the whole datastore. A group in the tooltip always carries its guest's name and the snapshot's date.

**PBS storage** -- Every datastore in the diagram is a ring with its usage and, if it is filling up, the PBS's estimate ("full ~04/27"). Yellow from 80 % or full within 60 days, red from 90 % or full within 14 days (also sent as a notification). A datastore expected to be full within 30 days gets a warning triangle next to its name (yellow, red from ≤ 14 days; tooltip: days and date). An estimate in the past (shrinking usage) is ignored, and so is any estimate while the datastore is less than 50 % full.

**Maintenance light** -- Every registered PBS in the diagram carries a badge with a word that shows whether you may restart or maintain it right now: *Free* (green: nothing runs and nothing is due within the hour), *Busy* (yellow: only a verify of one group, a prune or a backup runs or is due, cheap to redo), *Do not interrupt* (red: a sync runs, also when another PBS pulls from this one, a garbage collection ("an abort loses everything") or a restore) and *Unreadable* (grey: the last cycle could not read the PBS, so whether something runs there is unknown). A click on the badge opens *Maintenance status – <PBS>*: what runs right now and since when, what an interruption costs and what is due within the next hour. The badge is read-only and visible to every role. It shows only while a cluster or a datastore is in dry run or a datastore is active, and the last look is at most 5 minutes old (the dialog says *As of the last cycle*). It cannot know what the PBS's own schedules or PVE's jobs will start later.

**Running backups** -- Above the table each running backup gets a tile with a progress ring, data written, expected finish and throughput (↓ read, ↑ write, ⇅ when both are equal); the whole ring turns slowly and pulses, so even an arc of a few percent visibly travels around. For a full read (dirty bitmap invalid or new) the expected finish separates real data from empty space: empty stretches pass at several GiB/s, data at the storage's speed. The remaining data is projected at the current data rate (median of the last 30 minutes), not at the average of the whole run — after a large empty stretch that would be far too optimistic. How much data is left comes from the disks' allocated size on file-based storages (qcow2/raw on directory, NFS, CIFS); without it the rest is assumed to hold data and empty space in the same share as what was read so far. Below, a disk bar (as for running restores) shows each disk with its size and storage colour, filled up to the part already backed up; the disk in progress pulses at its edge. PVE backs up the disks one after another, in the order of the log ("include disk …"). In an incremental run each disk counts only its changed part (dirty bitmap); an unchanged disk is full at once. A backup taking clearly longer than usual shows "slow, usually 40 min". Clicking a tile jumps to the VM. In the table the row is filled up to the current percentage and marked blue on the left; its tooltip shows start, ETA and data volume. The display refreshes every 30 seconds without reloading the page; the page itself never waits for PVE but fetches the progress right after loading. On the overview, each cluster row shows how many backups are running (with nothing recent cached the page waits up to 4 seconds for PVE), and "1 replication" while a PBS sync job copies into the cluster's datastores (tooltip: source → target).

**Deleted VMs** -- VMs that no longer exist in the Proxmox cluster are shown greyed out with a **deleted** badge (tooltip: since when) as long as backups of them remain. They raise no backup or restore warnings. While their last backup is still copied offsite, their row carries the *Offsite sync* mark too. The expanded row still shows the volumes with their sizes, but no restore settings. Once no backups are left, the VM is removed from the database on the next sync, including its restore-test history -- but only if every PVE node, storage and PBS datastore was reachable during that sync.

**Deleted guests and the conductor (since v3.43.11)** -- A guest counts as *no longer in PVE* when the last successful PVE sync no longer listed it – never merely because its node is offline, and never after a sync that returned no guest at all. Backup Sentinel then no longer plans it (not in a dry run either), does not count it as due in the night line and reports no outdated backup. The *Readiness* tab lists it in the box **No longer in PVE** (below the boxes *Readiness* and *PVE prunes by itself*) with its last backup and where its backups lie (PBS | datastore | namespace, snapshots, space taken where counted). Backup Sentinel keeps these backups and never deletes them; to free the space, remove the backup group in PBS by hand – prune no longer shrinks them since no new backup arrives. If the same VMID appears again it is a normal guest. Under the night line the open and failed guests are listed by name with their reason.

**Mobile view** -- On narrow screens (phones) the table is automatically turned into cards: one card per VM with labelled fields, so nothing is hidden behind horizontal scrolling.

### Documenting Restore Tests by Hand (Restore area)

Restore tests that were not run by the automation (a restore drill, a file restored by hand) are documented on the **Restore** page (`/restore`), in the box *Document manual restore tests* below the run history. Operators and admins see it; viewers do not.

1. Select one or more guests. The list covers the guests of all clusters, grouped by cluster name (select several with Ctrl/⌘), so one drill that spans clusters is a single entry.
2. Choose the test date.
3. Select the result: **Passed**, **Limited** (partially successful) or **Failed**.
4. Select the recovery type: **Full** (complete VM restore), **Partial** (partial data) or **File** (individual file recovery).
5. Enter the duration in minutes and, optionally, an evidence note or log.
6. Save.

Every guest gets its own test; the entry is checked as a whole first, so a mistake saves nothing. Each saved test is recorded in the audit log and counts at once in the VM tables, tiles and reports. The box *Manually documented tests* below the form lists the latest 20 across all clusters (VM, cluster, date, size, duration, status, note); tests the automation ran are in the run history above.

---

## Reports

The reports page (`/reports`) produces the **NIS2 evidence report** for data backup (NIS2 Art. 21 (2) c): proof of gap-free backups and logged restore tests. It is written for the IT lead, management and auditors: an executive summary first, the evidence behind it.

### The two key figures

- **Backup continuity** -- share of time in which every VM had a successful backup no older than its RPO (VM policy, default 24 h). Every VM that requires backups is measured -- VMs without a backup job too (as daily) -- from when Backup Sentinel first saw it. Backups later removed by retention still count. A **gap** only exists when more than **RPO + 12 h** lie between two successful backups, so shifted start times don't count. Then the whole time beyond the RPO counts. **Weekly backed-up VMs** are nearly stateless: one successful backup in the month is enough; without one, the whole month is a gap (while the month runs, a backup no older than 31 days also counts). Target ≥ 99 %, remark from 98 %.
- **Restore evidence** -- share of VMs requiring tests with a passed (or limited) restore test within their test interval (the VM's cadence), automatic or documented, on the last day of the period. Target ≥ 90 %, remark from 80 %. An attempt that did not fully pass is left out of the whole report when the same VM passed a test later that month.

Percentages are whole numbers, **truncated, never rounded up**: 100 % only when nothing was missed. Colours follow the printed number. The overall rating ("Met", "Met with remarks", "Action required") is the worse of the two figures; a VM outside its RPO at the end of the period makes it at least a remark.

### The page

At the top: the current month up to today -- continuity, restore evidence, gaps, VMs without a valid test and the rating. **Preview** opens the report in the browser; **Create interim report** archives the current state as PDF. Below, one row per cluster with the same tiles and its rating; the **Preview** tile shows the report of just that cluster.

### The report (PDF)

1. **Overview** -- the rating in plain words, both key figures as rings with their target, four figures (successful backups, gaps, passed restore tests with average duration, VMs without a valid test), both figures over 12 months (axis always from 0 %; months before recording began stay empty, never 0 %), a cluster table with traffic lights.
2. **One page per cluster** -- rating, key figures, both figures over 12 months, a strip with continuity per day, the gaps beyond RPO (last backup before, next backup, hours over RPO), the test status of the VMs (valid, overdue, never tested), the tests due and the period's restore tests.
3. **Appendix** -- all gaps, the complete **restore test log** (every finished test with the snapshot's date, result, duration and every single check with its result: ICMP, ARP and each TCP port), the **backup calendar** per VM and day, and a page on the **method**.
4. **Appendix "Conductor: what Backup Sentinel ran itself"** (only when Backup Sentinel ran, held back on purpose or switched something itself in the period) -- per datastore a table: carried out, failed, aborted, outcome unknown, held and success in percent (whole, truncated) per kind (backup, sync, verify, GC, prune, protection, restore test); a failed attempt is not counted when it succeeded later in the period (a verify or protection: the same snapshot; a backup, GC or prune: the same group within 24 hours). A backup waiting for its node, a free slot, the result of its last run, the night window or PVE's lock counts as held. Below it every switch and takeover with its date (no time of day), target and change, without failure texts – for a cluster also its takeover and hand-back with the PVE backup jobs switched off or on and the emergency backup jobs created or removed (by id), and its pause and stop; for a route its takeover and hand-back with the PBS sync jobs whose schedule was removed or restored and the emergency sync job, and its mode. A pull waiting for its route's switch, a free slot, a namespace pull, a busy end, its back-off or a stopped cluster counts as held; one that could not read the group's owner or found a schedule on its slot job counts as failed. The weekly report has one line per datastore for it ("1× GC · 3× prune · 1 failed · 2× held", the last 7 days). Older months (more than 85 days back) do not get this appendix. The "held" count starts with the update: the first report after it counts holds of the last 12 days only (older decisions are already deleted then).

Each report also produces one PDF per cluster (its cluster page and that cluster's appendices) and a JSON file with every computed value.

### Report archive

At the bottom: every report created, with month, creation time and kind (automatic or interim). **Overall** downloads the overall report, the cluster names their cluster PDF, **JSON** the data. Reports are stored in the `/reports` volume. An archived report is the frozen evidence of its month and does not change, even if VMs are deleted later. **Delete** removes a report with all its files after a confirmation.

When the report layout changes in a way that concerns the archive too, Backup Sentinel rebuilds the archive once after the update: reports in the old layout (interim ones too) are replaced by the monthly report, and every finished month since recording began gets a monthly report, without email. Recording of a cluster begins when it was added to Backup Sentinel; older snapshots only show what retention left over and are not measured. Reports created afterwards use today's RPO and test settings; their creation date is in the footer.

The previous month's report is created automatically with the first sync after the month changes and, if email is enabled, sent as PDF. An interim report does not suppress the automatic monthly report.

---

## Notifications

The notifications page (`/notifications`, bell symbol in the header) lists the notifications sent in the last 30 days, newest first, 50 per page.

- **Filters** -- Type, cluster and channel (Gotify / email); **Reset filters** clears them.
- **Columns** -- Time, type, cluster, message and channel. Clicking a message shows its title and full text.
- **Export CSV** -- Downloads the filtered list as `notifications.csv` (semicolon-separated).

Only notifications actually delivered are listed. Entries are kept for 90 days.

---

## Settings

The settings page (`/settings`) is the central place for managing clusters, PBS connections, and notifications. It has four tabs: **Clusters** (clusters, PBS connections, new cluster, governance), **Notifications**, **Appearance** and **Change log**. The active tab is part of the address (e.g. `/settings#benachrichtigungen`), so links open that tab directly; the arrow keys switch between tabs.

### Add a New Cluster

1. Enter a **Cluster name** (e.g. `pve-prod`).
2. Enter the **PVE API URL** (e.g. `https://pve.example.internal:8006`).
3. Click **Prepare Cluster**.
4. A bootstrap script is displayed. Run this script on any node of the Proxmox cluster to create an API token and register the cluster automatically.
5. The page polls for completion -- once the script finishes, the cluster appears in the list.

### Manage Clusters

Each registered cluster is shown as a card with:

- **Sync button** -- Trigger an immediate sync.
- **Cluster name link** -- Navigate to the cluster detail page.
- **Rename button** -- Change the display name.
- **Delete button** -- Remove the cluster and all associated data.
- **PVE URL** -- The configured API endpoint, preceded by the PVE sync symbol (colors as on the overview, tooltip with the last sync, click opens the log).

### PBS Connections

Each cluster card has an **Add PBS** button to connect a Proxmox Backup Server:

1. Click **Add PBS**. A bootstrap command is shown; there is nothing to enter, the script detects the PBS name and API URL itself.
2. Copy the command and run it on the PBS host as root.
3. The page waits for completion. Once connected, the PBS appears under the cluster with its own sync symbol (click opens its log).

Above the PBS sits **NIS2 evidence from**: the first month the NIS2 report measures for this cluster. It is needed when the VMs moved in later and brought older snapshots — otherwise they would count for months in which the cluster was still empty. Empty = since it was added to Backup Sentinel. Before it, the cluster appears in no report, and months without any measured VM get no report at all. A change recreates the monthly reports in the archive right away in the background (without email); interim reports stay.

Each connected PBS has two fields:

- **Namespace** -- Limits the connection to this namespace and its children, e.g. the target of a pull sync holding this cluster's copies. Empty = root namespace only.
- **Aliases** -- Other host names or IPs under which PVE or a sync remote knows this PBS (comma separated). Only needed when Backup Sentinel cannot recognise the PBS itself, e.g. in a separate backup network.

PBS connections can be removed individually.

### Notification Settings

The **Notifications** tab configures the notification channels:

**Gotify (push notifications):**
- Gotify server URL.
- API token (stored encrypted).
- Enable/disable toggle.
- Test button to verify connectivity.

**Email (SMTP):**
- SMTP host, port, TLS mode (SSL/STARTTLS/none).
- Username and password (stored encrypted).
- Sender address and recipient list.
- Enable/disable toggle.
- Test button to send a test email.

**Quiet Hours:**
- Enable/disable quiet hours.
- Start and end time (e.g. 22:00 -- 07:00).
- During quiet hours, Gotify messages are held back and sent together once quiet hours end. Emails are not affected.

**Notification types** -- Gotify reports:

| Type | When | Priority |
|------|------|----------|
| Backup critical | A VM's backup is critically old or missing | 8 |
| Size anomaly | A backup is clearly larger or smaller than the VM's average | 5 |
| Sync failed | A cluster sync failed | 7 |
| Sync overdue | No successful sync for 24 hours (once per outage; **also by email**) | 9 |
| Restore overdue | A restore test is overdue (only if switched on, see below) | 6 |
| Backup slow | A running backup takes clearly longer than usual (once per run) | 5 |
| Datastore nearly full | A PBS datastore is filling up | 8 |
| Verify failed | A PBS verify of a backup failed (once per snapshot) | 8 |
| Unencrypted | A cluster has unencrypted backups | 6 |

The same alert is sent at most once per 24 hours. Gotify messages are collected for 5 minutes; if nothing new arrives, they go out as one message ("Backup Sentinel: N alerts") with the highest priority among them. Email is used only for sync outages over 24 hours, the monthly PDF report and the weekly report.

**Overdue restore tests** -- In the Gotify block, *Send a warning for overdue restore tests* can be switched on (default: off). Each sync then reports guests whose last restore test is older than their interval, once per guest and day, with the days overdue. Guests never tested ("open") raise no warning.

**Weekly report** -- With email enabled and *weekly report* switched on (default), a designed HTML email (with a text version for clients without HTML) arrives every Monday from 7:00: logo and wordmark as in the web interface, the week's verdict ("All good" or "N items need attention"), key figures and one line per cluster with VMs, nodes, encryption and what needs attention (critical, warnings, failed backups, due restore tests, sync failures), then the problems -- backups, verifies, nearly full datastores (with fill level) -- and, as information, the week's full runs and VMs with a single backup location, finally the restore-test status. VM names link to their cluster (requires `APP_URL`). The **Weekly report preview** button shows the report as it would be sent now. If the server was down on Monday, the report is sent later that week.

### Appearance

The **Appearance** tab sets the colours of the interface:

- **Preset:** *Neutral* (default).
- **Four base colours:** primary, accent (main action), background and running backups. All other tones, including dark mode, are derived. A preview shows the result before saving.
- **Contrast check:** saving checks WCAG contrast (text ≥ 4.5:1, running backups ≥ 3:1). Poor readability shows a warning with the measured ratio; the setting is saved anyway.
- **Custom CSS** for anything the base colours don't cover (e.g. dark-mode tones); not used by the PDF report.
- **Reset to preset** removes custom colours; the custom CSS stays.

Changes are recorded in the settings audit. The PDF report uses the primary, accent and running colours.

### Governance Panel

A sidebar panel summarizes the NIST CSF 2.0 alignment:

- **Identify** -- Asset inventory via PVE/PBS sync.
- **Protect** -- Encryption monitoring, backup policy enforcement.
- **Detect** -- Automated alerting on failures and anomalies.
- **Recover** -- Documented restore tests with compliance tracking.

### Settings Audit Log

Changes to settings are logged with a timestamp and the user who made them (taken from the OAuth2-Proxy headers), and so are adding and deleting clusters and PBS, manually recorded restore tests, and every report created or deleted, with its SHA-256 checksum.

The log can only grow: the database refuses changes and deletions, and every entry carries a checksum over itself and the entry before it. The line above the table says whether the chain holds — or from which entry it does not.

Archived reports carry a SHA-256 checksum too (tooltip on the creation date). If a file later differs from it, the archive shows a ⚠ and the download is refused. Only admins may delete reports.

---

## Theme & Language

### Theme Switching

Backup Sentinel supports three theme modes. The switcher in the header cycles through them:

- **Light** -- Light background with dark text.
- **Dark** -- Dark background with light text.
- **Auto** -- Follows the operating system preference (`prefers-color-scheme`).

The selection is stored in the browser's local storage (`bsentinel-theme`) and persists across sessions. It applies to this browser only.

### Language Switching

The application is fully bilingual (English and German). The language button in the header (EN / DE) switches it. The selection is stored per browser in the `bsentinel-lang` cookie and applies to all UI labels.

Everything generated on the server -- PDF reports, Gotify and email notifications, the weekly report and sync logs -- uses the server language set by the administrator (`BSENTINEL_REPORT_LANGUAGE`, default German), regardless of the UI language.


## Automated restore tests

Configure the dedicated PVE-Restore host once under **Settings → Restore server**. Then enable the test **per VM** (in the VM settings panel on the cluster page): pick a cadence (month/quarter/half-year/year, default half-year), optional TCP ports (e.g. 3389, 445) and whether to hold on failure. **Test now** queues a run immediately.

The **Restore tests** page (`/restore`) shows running runs with percent and expected finish ("until 16:20", like the backup tiles; with the date on another day). The disk bar below fills disk by disk with the share already copied; the disk being restored pulses at its edge. It also shows the host capacity and — after a failure with hold — the held environments. There you can **re-test** after a fix, **document as successful** on success (which reaps it), or **reap** it. The queue can be paused/resumed manually. When a queued test does not start, the reason stands under its name (e.g. *Waiting: storage … is disabled on the restore host*, no room on the target storage, too little free RAM); the tests behind it run all the same, and the waiting one is checked again on every pass. A test whose source cannot be read is also shown in the **error banner** at the top of every page – like every other state in which Backup Sentinel's own work is failing right now (the restore queue does not run, emergency backup jobs not moved, the run stands still). The banner stays for as long as the state lasts and cannot be dismissed; each line leads to where it can be looked at.

This works the same for **VMs and LXC containers** — for a container just enter its service port as a TCP port (e.g. `5403` for a Corosync Qdevice), and the test verifies after the restore that the container boots and answers on that port.

**Restore tests and the conductor.** When the datastore a scheduled test reads from is *active* in the conductor, the test waits until no garbage collection runs there and, on a slow datastore, nothing else heavy, and never starts during PBS maintenance, a stop or a pause. Why it waits is shown on the restore page under the run and in the cluster's Run box (lane *Restore tests*). In dry run this is only recorded; manually started tests never wait. Details: admin guide, *Restore tests and the conductor*.
