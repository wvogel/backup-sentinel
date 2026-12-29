# Changelog

All notable changes to Backup Sentinel are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [v4.82.0] - 2026-12-29

### Changed

- A guest seen for the first time is restore-tested automatically, once a month. Existing guests and templates keep their settings.

## [v4.81.6] - 2026-12-28

### Changed

- The snapshot of a backup on request is protected right after the backup instead of after the next snapshot listing.

## [v4.81.5] - 2026-12-28

### Fixed

- German wording of the folded protection ticks in the run view ("3× Schutz gesetzt").

## [v4.81.4] - 2026-12-28

### Fixed

- The run view draws a cluster's maintenance window for an active cluster too: in the time axis and behind every lane that shows the night.
- Guests held for the same reason are listed together and the reason is named once.

## [v4.81.3] - 2026-12-26

### Fixed
- **A page loaded right after a restart gets its maintenance lights without a reload.** Until the
  conductor's first tick there are no lights, and a cluster page loaded in that minute stayed without them:
  it had nowhere to ask and nothing to renew. Every cluster page now asks for the lights, and one that has
  none puts them in once the first tick is there - the light into its PBS box, the dialog with it.

## [v4.81.2] - 2026-12-26

### Changed
- **A sync that finds nothing new writes far less to the database.** Every sync cleared and rewrote the
  storages and locations of all backups, the last backup of all guests and their HA state, whether or not
  anything had changed - a few thousand rows rewritten every few seconds, and most of the database's
  write load. Each of the three is now written only for the rows whose value really changed.

## [v4.81.1] - 2026-12-26

### Fixed
- **The maintenance light no longer shows a task that ended long ago.** The light at a PBS box and its
  dialog ("Running now", "Due within the next hour") were built when the page was loaded and never again:
  a backup of three minutes stayed "running" until the page was reloaded. The open page now asks for the
  lights every ten seconds and puts the conductor's last state in place - the light, and what the dialog
  lists, open or not; its forms are left alone. What it shows is as old as the last tick (up to a minute),
  as the dialog's "as of" says. Without a recent tick the lights are hidden instead of showing an old state.

## [v4.81.0] - 2026-12-26

### Changed
- **A running task in a datastore's tooltip has a headline band of its own.** The line of a running verify
  or garbage collection ("Verify … · since 01:27") stood as one more row under the datastore's figures.
  It is now a second band across the whole tooltip, in the colour of a running task and with its duration
  at the right end, so it is plain that the rows under it belong to this task only. Two tasks at once get
  one band each.

## [v4.80.1] - 2026-12-25

### Fixed
- **A running sync no longer says "about 1 min left" for a volume that runs on.** The rest by volumes
  is counted at the pace of the volumes that are through, per byte of their size - which holds only while
  each volume has the same share of new data. A large volume with little new data made the next one a
  matter of minutes. Once the volume being pulled has taken longer than counted, it now counts as its
  upper bound (all of it fetched at the rate measured), the row says "at most", and the end is no longer
  called measured.
- **A volume that is through is no longer counted as "already there" as well.**

## [v4.80.0] - 2026-12-25

### Changed
- **A running sync's tooltip is laid out in rows like a running verify's.** Below time and place stand
  "Ran", "Done ≈" (or that it takes longer than estimated), "Total ≈" with what it is counted from, and
  "Left" by time and by volumes. The volumes follow as a section: its head says how many are still open,
  their size and whether the pace is measured; each volume that is through has a row with its size and
  rate, the one being pulled a moving bar and since when.

## [v4.79.0] - 2026-12-25

### Changed
- **The run tab's tooltips follow one rule for what stands in the headline.** The headline names what and
  whom ("Sync · NAME vm/104") and at the right how long it took (a planned task: its estimate). When, where
  and what was moved stand below as rows, the same for every kind and in this order: time, place
  ("PBS | datastore | namespace"), node, then "Written" or "Transferred" with the mean rate. A real task
  on a datastore's lane names its place also without a namespace; a planned task's time no longer repeats
  its duration.

## [v4.78.0] - 2026-12-25

### Added
- **Backups and syncs show their rate in the run tab's tooltips.** A finished backup names its mean rate
  beside what it wrote and how long it took; a finished sync beside what it transferred (a line rate, in
  bits; left out below 1 Mb/s). A running backup shows the read and write rates its log says right now.

## [v4.77.0] - 2026-12-24

### Added
- **A running restore test shows when it would end.** In the run tab the test's bar goes on dotted to its
  expected end, and its tooltip says how far the copy is and the end: counted from the copy's own pace so
  far plus the time the last tests took after their copy; after the copy from that time alone; at the
  latest the end of the checks' window. Before the copy has made progress no end is named.

## [v4.76.1] - 2026-12-24

### Changed
- **The compact plan mark says a guest's own retention like the retention mark does.** Below the backup
  target, and below the offsite target, stand the guest's own values and the default they replace as two
  short rows, in place of long sentences that repeated the place.

## [v4.76.0] - 2026-12-24

### Changed
- **A run's kept screen shows in the tooltip.** Hovering the screen symbol of a restore test shows the
  picture small, with the guest, the cluster, when it was taken and how long after the guest's start; a
  click opens it in full size as before.
- **The retention mark at a guest's plan has the headline in parts.** The guest and the place the
  retention applies to stand in the headline; the guest's own values and the default they replace stand
  below as two rows.

### Fixed
- **A waiting restore test no longer has a tooltip that says "queued".** The cell already says that the
  test waits; the same for a planned one.

## [v4.75.1] - 2026-12-24

### Fixed

- **The PBS mark on the overview no longer repeats the PBS's name** under its tooltip's headline, as on the cluster page since v4.73.0.

## [v4.75.0] - 2026-12-24

### Changed

- **A running task in a tooltip stands in columns.** Under the task's head, the details are pairs in two columns instead of a list of sentences: total (with its bar), now, done, last run; for a garbage collection the phase ("1 of 3") and its state.
- **A running verify's counter stands in the task's head**, at the right before "since": "5 of 12 groups", or "3 of 4 snapshots" as PBS really counts a group's verify. The total's row below keeps the bar and the share.
- A task's head says "since 04:10 · 1 h 24 min" instead of "running since 04:10 (1 h 24 min)".

## [v4.74.0] - 2026-12-24

### Changed

- **A guest whose backup is switched off gets no warning for an old verify.** Nothing new comes for a retired guest, so "not verified for 30 days" no longer applies to it; a failed verify still counts.
- **A running task without a reported progress says nothing about it**: the line "no progress reported yet" is gone.
- **More tooltips with the headline in parts**: the TLS lock (certificate, host and port, state at the right), and in the guest list the plan's warning sign and its note.

## [v4.73.0] - 2026-12-24

### Fixed

- **A guest whose backup is switched off has no stale copy.** With the backup off on purpose (a retired guest), no server is fed any more: the copies it has count as they are, the protection mark stays green and the guest is no problem for it.

### Changed

- **More tooltips with the headline in parts.** In the run tab: the status symbol of a row names what, whom and where; the verify mark at a datastore's lane carries "1 of 2 groups current" at the right, the GC mark its own headline.
- **The PBS mark's tooltip** no longer repeats the PBS's name under the headline, and the hint to click for the log is its last line, after what runs on the PBS.
- **A long place in a tooltip's headline takes the next line whole** instead of breaking in a narrow column beside the subject.

## [v4.72.0] - 2026-12-24

### Fixed

- **Muted text in a dark tooltip is readable again.** Since v4.69.0 two of the dark tooltip's colours (muted text and the fainter step) were empty: a chart's labels were black, and the place in the headline took the headline's colour. A test now refuses a colour defined as itself.

### Changed

- **The node filter above the guests looks like the page's tabs**: words on a line, the chosen one in the accent colour with a bar under it.
- **More tooltips with the headline in parts.** In the guest list: the guest's state, the 30-day bars, the protection mark, the plan, the restore marks and the row of a running backup name the guest and its node. A restore test's duration names the guest, its cluster and the size, with the phases as pairs below; the restore test's bar in the run tab names what and whom, the datastore and how long it took.

## [v4.71.0] - 2026-12-24

### Changed

- **A tooltip's headline has three parts.** The subject at the left in the tone's colour, its place beside it, and the figures at the right end; a long headline is no longer dropped. So far: the bars of the run tab (what and whom, where, what a backup wrote and how long the task took; a planned one says from where to where and its estimated duration), a datastore (its PBS, used of total and the share; the tone follows the fill), a node (its cluster), a guest's name (its node), a route or sync job (from where to where) and the PVE and PBS marks. What the headline says is no longer repeated below it.
- **A task not started by Backup Sentinel keeps its subject as the headline.** "foreign" stands beside it; the sentence follows below.
- **Tooltips have 8 px corners; bars and rings have round ends again.** Bars in a tooltip are 6 px high. All of them stay one colour, without a fall of colour or a glow.

## [v4.70.0] - 2026-12-24

### Changed

- **The main menu stands at the left, beside the name.** Backup, Restore and Reports follow the name; notifications, settings, language, theme and sign-out stay at the right end.
- **A page's tabs are words on a line.** The tabs of the cluster page and of the settings are no longer buttons: the open one is in the accent colour with a bar under it. The node filter keeps its buttons.
- **Box headings are in normal case**, no longer in small capitals.

## [v4.69.0] - 2026-12-24

### Changed

- **Tooltips are flat and quiet, and light in the light theme.** No fall of colour in the background or the headline, no inner shadow, two weights of type (400 and 500) in place of bold, and the headline's mark is an outlined circle with its sign. In the dark theme the tooltip stays dark; in the light theme it takes the theme's own panel, line, text and state colours, so a custom theme carries through. Section names are no longer in capitals.
- **Rings and bars are one colour, with straight ends.** The fill of a datastore's ring, the "backup current" bar and every other ring and bar lose their fall of colour, their glow and their round ends; the light of a PBS box loses its glow.
- **A finished restore test's card names the guest in its headline.** Name and number, the cluster, and at the right the size, the pace of the copy (the average over the whole restore) and how long the whole test took; the result word stands there only when the test did not pass. The checks are in the order they answered. Where the address came from is a note of its own, in the order of time: heard on the test network (ARP), then reported by the guest agent; one address from both is said once.

## [v4.68.1] - 2026-12-23

### Fixed

- **A waiting restore test no longer says that the run's state is not current.** Right after an app start, before the first pass, every waiting test carried that line, and kept it for as long as a restore test ran. It told nothing: the row says that the test waits, and a reason stands there only when there is one.

## [v4.68.0] - 2026-12-23

### Added

- **The restore host's small graphs say what was measured when.** Under the pointer a vertical line marks the sample, with its time beside it; the caption and the headline of every tile show the values of that moment instead of the current ones, and the line stands in all tiles at once. A curve kept from before this version starts anew, as it carries no times.

## [v4.67.6] - 2026-12-23

### Changed

- **The active Restore entry of the menu is in the active colour as a whole.** Since v4.67.5 its word and line were, while the icon kept the colour of the queue's state. The icon follows now; a running queue is still told by its turning.

## [v4.67.5] - 2026-12-23

### Changed

- **The number of disks stands before a guest's size.** In the guest list of a cluster, the restore tests' tables and the dashboard the count followed the size ("1,4 TB ·3"), which pushed the sizes of guests with several disks out of line. It now reads "3· 1,4 TB", and the sizes of the column end flush.
- **A restore test that has not run yet says so in a word.** The status column showed "…" for a waiting and for a planned test; it now reads "queued" and "planned".
- **The duration of a restore test stands right-aligned,** as the size beside it, so the dash of a test without one lines up with the times.
- **The Restore entry of the menu is marked like every other active entry.** On the Restore pages its word and line took the colour of the queue's state instead of the active colour. Now only its icon keeps that colour.

## [v4.67.4] - 2026-12-23

### Fixed

- **A waiting restore test stops naming a task that had only just been started.** When the gate answered in the very pass that started a verify, the answer carried no task id, and the check whether the named task still runs gave up on it: every waiting test went on naming that verify for as long as tests ran, also over an app start (the two releases before this one did not cover it). Such a task is now told by what it is and what it works on.
- **The waiting restore test's reason has no tooltip any more.** It repeated the chips of the row in a sentence, under the headline "VMFilter": the column heading's words with those of its filter menu. A tooltip's headline taken from a column heading leaves the filter menu out now.

## [v4.67.3] - 2026-12-23

### Fixed

- **A reason kept over an app start is not shown once its task has ended.** For five minutes after a start the waiting restore tests show the reason kept from before it, and that path did not check the task it named: after an update the queue named a verify that had ended half an hour before. A kept reason that names a task is now shown only while a tick of the running app still sees that task; until the first tick it is not shown at all.

## [v4.67.2] - 2026-12-23

### Fixed

- **A waiting restore test drops its reason as soon as the reason is gone.** While a restore test ran, the tests behind it went on naming the task they had waited for before, a verify that had ended a quarter of an hour ago. The check whether that task still runs looked at the state the queue had seen when it last asked, and the queue does not ask while a test runs. It now reads the current state.

## [v4.67.1] - 2026-12-23

### Changed

- **A verify reads with four threads unless set otherwise.** On a RAID 5 of four HDDs behind 10 GbE one reader kept the disks 46 % busy, two 69 %, three 82 %, and verifies read from the datastore at 97, 116, 131 and 174 MiB/s with one to four readers (different groups, so a tendency, not a benchmark). An empty *Verify: read threads* now means 4. The minimum of 2 that v4.67.0 brought is gone again: the field takes 1 to 32, for whoever wants a single reader (a 1 stored before v4.67.0 was set to empty by that release and has to be entered again). The rule of thumb behind the *?* is now: start at 4 and adjust it until the disks are about 90 % busy during a verify.
- **The verify chip lists the open groups in the order they are verified.** Its text named the overdue groups first and then the ones open the longest, which said nothing about what comes next. It now starts with the group being verified and goes on in the planner's own order: the longest verify first, by the group's last successful one. What may hold a group back at a given moment (a write into it, the night's backups, a pull's window) is not in the list. The order itself came with v4.67.0; this release adds its test.

## [v4.67.0] - 2026-12-23

### Changed

- **A verify reads with two threads at least.** With one reader a verify fetches chunk after chunk, and even a RAID of four HDDs behind 10 GbE stood at under half its load while the verify crawled. *Verify: read threads* of a datastore now starts at 2, an empty setting means 2 (it was 1 on a slow datastore and the PBS's own single reader elsewhere), and a stored 1 becomes the empty setting. As before only on a PBS from 4.1 on, and from the next verify on.

## [v4.66.5] - 2026-12-23

### Fixed

- **A verify's volume that was read in seconds says seconds.** In a verify's tooltip every volume or snapshot through in under a minute stood with "1 min", beside a pace that made it a second (140 MiB at 2,2 GiB/s). It now reads "42 s", and "< 1 s" below a second; from a minute on as before.

## [v4.66.4] - 2026-12-23

### Added

- **An ended verify keeps in its tooltip what the running one showed.** While a verify ran, its tooltip in the Run timeline named the snapshot, the whole, the pace, the errors and every volume with size, data, time and pace; once it had ended, only its time and result were left. Backup Sentinel now keeps these figures when it settles a verify of its own (one more read of its log, and the archives' sizes from PBS), and the tooltip of the ended verify shows them in the same rows. A verify of several snapshots shows the first one volume by volume and the later ones together, since PBS reads only what is new of those. Verifies of the last eight days that ended before this release are read from their PBS logs a few per minute, as long as PBS still has them; where a log is gone, the tooltip shows the data per volume that was kept earlier, without time or pace. Verifies that Backup Sentinel did not start are as before.

### Changed

- **The night's line under the Run timeline says when, and names no state without a guest.** It read "Tonight: 24 of 24 due guests backed up, 0 running, 0 open, 0 failed." at any hour, also long after the last backup. It now names the span - from the night's start until the last backup of Backup Sentinel ended ("Night 22.12. 18:30 – 19:51: 24 of 24 due guests backed up."), "since" its start while guests run or are open - and lists running, open and failed guests only where there are any.
- **Restore tests that wait are no rows of the Run tab's list any more.** Every scheduled test held back by a busy datastore or a due verify got a row of its own ("Restore test waits: …"), dozens at a time and each naming the datastore twice. Backups and verifies that wait their turn are not listed either. The list shows a restore test when it may start; the restore page still names each waiting test's reason.
- **A window's tooltip in the Run timeline has a headline and one line per route.** A pull window listed all its routes and its time in one running text. The headline is now "Pull window" (or the night's), below it stands when, then each route on a line of its own as "PBS | datastore | namespace".

## [v4.66.3] - 2026-12-22

### Fixed

- **A guest's size is rounded to the nearest, so the total reads as its disks add up.** Disk sizes and their total were rounded down to two figures: disks of 150 GB, 1 TB and 250 GB (1,39 TB together) stood as "1,3 TB". The sizes of disks and of a guest's disks together are set values and are now rounded to the nearest ("1,4 TB") in the guest table, the disk bars and the restore tests. Measured and estimated amounts (progress, storage use) are rounded down as before.

## [v4.66.2] - 2026-12-22

### Fixed

- **The Restore tests box on the overview is as high as a cluster row while no restore test runs.** The queue's symbol stood above its state ("44 waiting", "Queue ready") and made the box nearly twice as high as the rows below it. Symbol and state now stand side by side, no higher than the tiles next to them.

## [v4.66.1] - 2026-12-22

### Changed

- **A backup's tooltip in the Run timeline says what was written as soon as the backup has ended.** The amount comes from the backup's vzdump log, which only the PVE sync read, once an hour: a backup that ended in between stood without it until then. Backup Sentinel now reads the end of the log when it settles a backup of its own and keeps the amount with the task. A backup someone else ran, a failed one and a log that names no amount are as before: the first gets it with the next PVE sync, the others show none.

## [v4.66.0] - 2026-12-22

### Added

- **Two themes, and an editor for the installation's own.** Settings → Appearance now offers *Neutral* (the colours Backup Sentinel ships with) and *Own*. The own theme has one colour set each for light and for dark with the same 22 fields, in groups: surfaces, lines, text, header, button, colours. Above each set a preview built from the interface's own parts follows every change at once. A field whose text is hard to read on its surface carries ⚠ with the measured contrast. *Copy from Neutral* fills the own theme with the neutral values. The theme applies to the whole installation; light, dark or automatic stays each user's choice in the header.
- Two tones a theme can now set: the header's active item (it was the header's text colour) and the colour of inactive symbols.

### Changed

- **The four base colours became the own theme.** An installation that had changed them keeps its look: they are read as an own theme in the same tones, and stored as one the next time the theme is saved. The dark tones are no longer derived from the primary colour, they are fields of their own.
- A change of a colour is one entry in the settings audit, named by set and field.

### Removed

- **Custom CSS.** The field under Settings → Appearance is gone, and what it held is no longer served; it is deleted the next time the theme is saved. Its tones belong in the own theme's fields. Check the appearance after the update if you used it.

## [v4.65.1] - 2026-12-22

### Added

- **A node's tooltip names the CPU's base clock where PVE reports it.** Intel carries it in the model's name ("@ 2.20GHz"), shown as "2.2 GHz" behind model and generation. AMD names none, and PVE reports no turbo clock at all (only the clock of the moment): nothing is shown for those rather than a guess.

## [v4.65.0] - 2026-12-22

### Added

- **A node says what it is built of and what its guests are given.** The tooltip at a node - in its row in the diagram and at its button above the guest table, both the same - names the CPU model, sockets × cores per socket, threads and RAM. The generation is added only where the model's name tells it by a fixed rule (AMD EPYC: "Zen 4"; Intel Xeon Scalable: "gen 3"); otherwise the model's name stands alone. Below it, the vCPUs and the RAM of the guests that run, each with a bar and its share of the node; what the guests that do not run would need on top is half transparent in the bar and stands as "+…" beside it. The RAM bar turns yellow at 80 % and red at 90 %, the vCPU bar at 150 % and 200 % (vCPUs are commonly overbooked). Templates do not count, a container without a core limit counts with 0 vCPUs.
- **A guest's name says what it is given, and a pinned VM carries a pin.** The tooltip at the name gives sockets × cores, vCPUs, CPU type and RAM (with the balloon's floor; for containers cores, CPU limit and swap). A VM bound to fixed host cores (CPU affinity) has a pin behind its name; the tooltip names the cores, plus NUMA and hugepages when set.
- The PVE sync reads `GET /nodes/<node>/status` once per online node for this (`Sys.Audit`, part of `PVEAuditor`: no new right). What a guest is given comes from the config the sync reads for the disks anyway and from `/cluster/resources`. The figures appear after the first sync on this version; an offline node keeps what was known.

### Changed

- The image is built with pip 26.3.1 (was 26.3); the audit job of the pipeline brings pip up to date before it runs.

### Fixed

- **A node's fleecing setting survives the PVE sync.** Every sync deleted the cluster's node rows and wrote them anew, which took the per-node fleecing setting hanging on them along. A node now keeps its row as long as PVE lists it.

## [v4.64.0] - 2026-12-22

### Added

- **A running verify shows two figures per volume: its size and the data read of it.** The card had one column that held the data read for a volume that was through and the disk's size for one that was not - so a thinly used 15 TiB disk was shown as "≈ 29 % · until 11:47" by its size, far later than it really ends. The rows now have "Size" and "Data" as columns of their own. For a volume not through, the data figure is what the group's last verify read of it (kept with that task when it ends; for a task from before this version its log is read once); share and end are counted from it.
- **Without a data figure, the card says so instead of guessing.** A volume no verify is known of shows "?" as its data, what was read of it so far, and the latest it can end ("at the latest", counted as if the disk were full); the task's end is then worded the same way.

### Changed

- A card with rows in columns may be wider (620 px instead of 480 px), so no column is cut off.


## [v4.63.10] - 2026-12-22

### Fixed

- **"Open since" of a group whose verify was cut off names when that run stopped.** The datastore chip's list said the present minute for such a group (v4.63.9), a time that moved with every look. It now says when the cut run verified its last snapshot.
- **While the next try of a cut group runs, the group is not counted as verified.** The chip went back to "Verify 100 %" the moment the retry started; the group stays open until that try has ended OK.


## [v4.63.9] - 2026-12-22

### Fixed

- **A group whose verify was cut off is no longer counted as verified, and is verified again at once instead of after the whole cadence.** PBS marks every snapshot a verify got through as verified, also when the task is aborted afterwards (a PBS shutdown, an abort for a backup). With a cadence set ("verify every N days") the group's turn was counted from those snapshots: the rest of the group stayed open for N days, and the datastore's chip said "Verify 100 %". A group whose latest verify did not end OK now keeps its turn until one ends OK - the planner starts it again (after its back-off), and the chip counts it as open.


## [v4.63.8] - 2026-12-22

### Fixed

- **A task aborted by PBS itself no longer looks like one that went well.** A verify cut off by a PBS shutdown ("Server shutdown requested - aborting task") was drawn like one of Backup Sentinel's own orderly aborts: pale, in the verify's colour - at a glance a green bar. An abort that was not Backup Sentinel's is now red in the chart and in the table (with PBS's words), as what went wrong. Backup Sentinel's own aborts stay pale with their reason. Nothing changes in how the group is planned: as before, PBS lists such a task as not OK, and the group's next verify waits an hour after it.

### Added

- **A verify that did not end well says when the next try comes.** The bar's hover and the table row of a group's latest failed or aborted verify name what stands between the group and its next verify, by the planner's own rules: "Next try: not before 01:23" (back-off), "after the group's next backup", "after the night's backups", "as soon as the datastore is free", "after 3 other verifies", "in the next cycle" and so on. The line is gone once the group has been tried again or nothing of it is open any more.


## [v4.63.7] - 2026-12-21

### Changed

- **How many snapshots a verify checks is counted once, at its start.** The card of a running group verify worked that number out anew on every refresh - from the task's log and the last observed state. It is known when the task is started (the snapshot it names, every snapshot with PBS's filter off, else what the filter takes) and is now stored with the task (`conductor_tasks.est_snapshots`, migration 57); card, ring and the bar's end read it. A backup that arrives meanwhile no longer shifts the count, and a log longer than the part that is read no longer loses it. A verify started before this, or not by Backup Sentinel, is counted as before.


### Fixed

- **The verify ring around a datastore's circle is back while a group's first snapshot is read.** Since v4.63.6 the ring's share was "0 of 5 snapshots" in that phase, and a ring of 0 % draws nothing - the verify looked as if it did not run. The ring now shows the first snapshot's measured share of volumes as part of the whole, and a running ring without a share while nothing is measured.


## [v4.63.6] - 2026-12-21

### Changed

- **A group's verify is planned with the measured time per further snapshot.** Before its start a verify was guessed as the largest open snapshot in full plus 5 % of the size of each further one. What a further snapshot really takes is about a minute, whatever its size (v4.63.5). The plan now takes the newest open snapshot in full (PBS takes it first and reads it whole) at the datastore's pace and 70 seconds for each further one. The pace learned from finished verifies counts the same way.


### Fixed

- **A group's verify looks like a group from its first second.** PBS logs its first share only when the first snapshot - read whole, hours for a large guest - is through. Until then the card showed the task like a verify of one snapshot: its volumes, no word of the group. The task's first log line says how many snapshots the group has, so the card now starts with "0 of 5 backups verified", the skipped ones and how many are still ahead, with the first snapshot's volumes below.


## [v4.63.5] - 2026-12-21

### Fixed

- **A group's running verify no longer times its later snapshots by the first one.** PBS reads a chunk once per task: the first snapshot it takes (the newest) is read whole, every later one only where it differs. v4.63.4 took the median of all snapshots through, the whole first one included - right after it, that was the first one's time for each of the rest. Measured on 39 verifies (303 later snapshots): a later snapshot takes about a minute whether the first took one minute or ten hours, so it is a time of its own and no share of the first. The end is now: the first snapshot by its volumes, each later one at what the later ones of this task took, else at what the datastore's last verifies showed, else 70 seconds.


## [v4.63.4] - 2026-12-21

### Fixed

- **A running verify of a group is no longer estimated as if every snapshot had to be read.** PBS counts all snapshots of the group, takes the newest first and skips the ones verified recently in no time at the very end - so "1 of 31" after the first of five open snapshots made the end look six times further off than it was. The card, the bar's end in the run view and the ring now count what the task really checks (the group's snapshots not verified on this datastore, or verified longer ago than the recheck days): "1 of 5 backups verified", a line "Skipped: 26 backups, verified already", and an end from what the snapshots through took each.


## [v4.63.3] - 2026-12-21

### Fixed

- **A tooltip's first column no longer wraps.** In a wide card (a datastore with a running verify and its volumes) the names "Full by PBS", "Full by trend", "Last GC" and "Next GC" broke into two lines each and made the card taller than its values need. The names keep to one line; the card may be 480 px wide instead of 440.


## [v4.63.2] - 2026-12-21

### Changed

- **Above each arrow of the diagram stands what flows there:** "PVE Backup" from the cluster to a datastore, "PBS Pull Sync" (or "PBS Push Sync") between datastores. Like the bandwidth, the words stand only where the arrow is long enough to hold them.

### Fixed

- **The guest count below an arrow that runs under the boxes is no longer cut by the card's edge.** A thin arrow reserved only as much room as its head, less than its words need.


## [v4.63.1] - 2026-12-21

### Changed

- **The own trend is always a second line in the usage chart.** The chart reaches to the day PBS expects the datastore full; the trend's line runs to that day and says there how full it sees the datastore ("Trend 80 %", whole and cut off). A trend that is full earlier ends at the top with its own dot and day. Without a forecast of PBS the chart reaches to the trend's own day, or a month on where nothing fills. Before, a forecast further off than twice the month was left out of the chart, so the second line was often missing.


## [v4.63.0] - 2026-12-21

### Changed

- **The maintenance status of a PBS lists its tasks in columns.** Kind, place, start, how long it has run and what stopping it costs stand at the same place in every row, instead of a wrapped sentence and a second line of explanation per task. The cost is a short word in the colour it gives the light (red: the work is lost or fetched again; yellow: cheaply made up); the sentence stands in its tooltip. The dialog is wider.
- **Beside PBS's full-date estimate stands Backup Sentinel's own, from the last two weeks.** PBS draws its line through the whole month; a fresh burst or a recent prune tells in the short one first. A datastore's tooltip names both ("Full by PBS", "Full by trend", or "not in sight" where the two weeks do not fill it) and the chart draws both lines, PBS's dotted and the trend dashed in another colour, each named at its end. Warnings still follow PBS's estimate.
- **An arrow that skips a column runs below the boxes.** It leaves its box downward, runs under all boxes and comes up into its target under the usage ring: two soft bends instead of four, and the arrows between neighbours stay among themselves. Where a box stands below the source or the target, it runs above in the same way; a line running back keeps its way through the gaps.

### Fixed

- **A sync line no longer runs out of a narrow box.** In a diagram of four columns at the page's full width the last box gave way and the source of its sync ("PBS | datastore | namespace") stood out over the right edge; the namespace now wraps on its own.

### Docs

- The screenshots of the README and the user docs are new, taken at the page's content width (1150 px).


## [v4.62.1] - 2026-12-21

### Fixed

- **A tall tooltip stays inside the window.** One that fits neither above nor below its element (a datastore with a running verify and its volumes) ran off the lower edge; the usage chart made it taller still.
- **A backup's written size is its own run's only.** Where the log of the nearest run was not read, the size of a neighbouring run of the same guest is no longer shown.


## [v4.62.0] - 2026-12-21

### Changed

- **A datastore's tooltip shows the usage of the last month instead of a bar.** The bar only repeated the ring. In its place stands a small chart of the month as PBS itself keeps it (the series its full-date estimate is drawn from, read with the usage as before, no further rights): the axis runs from 0 to the capacity, and where PBS expects the datastore full within twice the time shown, a dotted line runs on to that day. A row above says by how much the usage changed. The series arrives with the next sync of the PBS.
- **A finished backup's tooltip in the run view says how much it wrote**, as its vzdump log counted it.


## [v4.61.0] - 2026-12-21

### Changed

- **A slow datastore is marked by a symbol, in the diagram too.** A small gauge carrying a 1 (the heavy tasks it takes at a time) stands beside the datastore's name in the diagram "Backup targets and replication", where nothing said so before, and at its lane in the run view, where it replaces the chip "slow". Its tooltip says what "slow" changes. A datastore without the mark is not limited.


## [v4.60.1] - 2026-12-21

### Fixed

- **The tint of a receiving datastore ended outside its box.** Its width was measured before the row got its words, so it reached past the box's right edge once the guest's name stood there.


## [v4.60.0] - 2026-12-21

### Changed

- **Results no longer lay a box over the page.** What used to dim the page and lock it for two seconds ("Saved", "Cluster renamed", "PBS removed", a failed save …) is now a small card in the lower right corner: it covers no content, the page stays usable, and a thin line runs out while it stays. A failure, and a result that needs reading, stays until closed (its ×, Escape). A message outlives the reload that often follows it and shows for its remaining time on the next page.
- **A finished sync says so where it was started.** The sync button turns into a check, the page loads the new data sooner than before (after 0.7 s instead of 2.5 s), and there the check stays for three seconds beside "up to date" while the table's rows flash once. No message over the page.
- Dialogs that ask for a decision (confirming a deletion, renaming) stay dialogs.
- **The diagram's receiving datastore keeps its chips.** The guest being backed up (or "2 backups") now stands behind "PVE · 24 VMs" instead of replacing it.


## [v4.59.0] - 2026-12-21

### Added

- **The diagram shows which datastore receives right now.** While a backup runs, the row of the datastore it writes to is tinted in the running colour from the box's left edge, where the arrow arrives, and names the guest being backed up ("NAME vm/102"; several: "3 backups") in place of its chips. Where one datastore of a box receives, the arrow slides to the height of its row; where several do, it stays in the middle and each row is tinted. A datastore a running sync pulls into is tinted as well. Nothing changes while nothing runs.


## [v4.58.0] - 2026-12-21

### Changed

- **The cluster's box in the diagram lists its nodes,** one per row with the number of its guests on one right edge, instead of repeating the two totals that already stand in the tiles above. A click on a node filters the table below to it and brings it into view; a node that is not online stands in the warning colour, a node without guests shows a muted 0. From nine nodes on the list runs in two columns. "Backup current" with its bar stays below.
- The box sets the common height of the diagram's boxes only where no column holds several of them; otherwise a long node list would make every PBS box and with them the whole diagram taller.


## [v4.57.2] - 2026-12-21

### Fixed

- **Tooltips: every column of values is right-aligned.** In the rows of a section (the volumes of a running verify) only the size ended on one edge; duration and pace began on one instead, so "1 min" and "4 h 33 min" could not be compared at a glance. Now all three end on their right edge.


## [v4.57.1] - 2026-12-21

### Changed

- **The diagram's arrows are quiet areas, no outlines.** An arrow has no line around it any more: it is one soft area that grows denser toward its head, with the bandwidth standing inside it and the guests it carries below. The three thicknesses stand further apart, so 10 Gb/s beside 600 Mb/s reads at a glance. While a backup or a pull runs, the arrow takes the running colour and a soft light passes through it, inside its shape (the moving points are gone).
- **Cards look as before v4.57.0:** flat, without the fall of colour, the shadow and the lift under the pointer. A box of the diagram under the pointer still makes its arrows denser. Rings, bars and the columns in tooltips stay as v4.57.0 made them.


## [v4.57.0] - 2026-12-21

### Changed

- **The diagram "Backup targets and replication" is drawn anew.** Its arrows are outlines, as thick as their line is fast (three steps: below 1 Gb/s, below 10 Gb/s, from 10 Gb/s). The bandwidth stands in the arrow's upper line and breaks it, the way a box's heading breaks its border; the guests the arrow carries stand below it. A sync runs over the lines of both PBS, so the smaller of the two "Line (Mbit/s)" settings counts. The cluster reaches its near PBS (the first column) inside its own network, shown as 10 Gb/s; a PBS further away it reaches over the near PBS's line and that PBS's own, again the smaller one. While a backup or a pull runs, the arrow takes the running colour and points of light move along it; an arrow too short for its label carries it above. A box under the pointer lifts slightly and lights its arrows.
- **The cluster's box in the diagram says something:** its nodes, its guests and how many of them have a current backup, with a bar.
- **Sync sources under a datastore read as three columns** that line up from row to row: mark, source ("PBS | datastore | namespace") and how long ago ("vor 5 h"; the exact time stays in the tooltip).
- **One look for cards, rings and bars throughout the app.** Cards fall softly from the panel colour to its darker sister, with a lighter upper edge and a shadow. Rings have round ends, a faint track and a soft glow. Bars are round and filled with a fall toward their colour. All of it is derived from the theme's own colours, so a custom theme carries through. The dot of a PBS's light pulses while the PBS must not be interrupted or is busy.
- **A ring's and a bar's colour follows the share alone:** green below 80 %, the warning colour from 80 %, the critical one from 90 %. A datastore's "full soon" estimate keeps its own warning sign beside the name.
- **Tooltips: columns instead of running text.** The rows of a section (the volumes of a running verify) put their bar, size, time and pace in columns of their own, so they line up from row to row; a running volume now also names its size first. A datastore's tooltip says its usage and its estimate as label and value, the usage with a bar.

### Fixed

- **A datastore ring in the warning state was drawn green.** A stray closing brace in the stylesheet made browsers drop the rule that colours it; only the critical colour worked.


## [v4.56.1] - 2026-12-21

### Changed

- A running verify or GC heads its details in a datastore's and a PBS's tooltip as a headline (what it is,
  and since when below it) instead of one more thin line.

## [v4.56.0] - 2026-12-21

### Changed

- **Verifies go before restore tests on a slow datastore.** When such a datastore became free, the waiting
  restore test took it (the queue asks every few seconds, a verify starts once a minute, and the plan judged
  the test first), so verifies and tests alternated. Now a test waits there while a verify is due and may
  start ("the due verify on … goes first"); on a fast datastore both still run side by side. A manually
  started test is not held, as before.

### Fixed

- A waiting restore test no longer names a verify (or another task) as its reason after that task has
  ended: while a restore test ran, the reasons of the waiting ones stood still.

## [v4.55.2] - 2026-12-21

### Fixed

- **A guest that is tested automatically is due by its cadence in the status too.** Two more rules kept such
  a guest "not overdue" while it stood in the restore queue: the old "no test" restore class (it has had no
  control since v3.1.0, but its value stayed in the database) and the backup policy "none". The status, the
  "restore due" count and the NIS2 report now count every guest with the automatic restore test switched on.

## [v4.55.1] - 2026-12-21

### Fixed

- **A guest's restore cadence is its due interval everywhere.** The guests' status and the NIS2 report still
  stretched it to at least a year for a guest that is backed up weekly, a leftover from the time the
  interval came from the kind of backup. The restore queue went by the cadence alone, so such a guest stood
  in the queue as "monthly" and "not overdue" at once. The status, the "restore due" count and the report
  now reckon with the cadence as set.
- The tooltip of a restore test in the run diagram names its source as "PBS | datastore" with the PBS's
  name, not as host/datastore.

## [v4.55.0] - 2026-12-21

### Added

- **A restored container shows its last log lines where a VM shows its screen.** A container has no screen,
  so during the test Backup Sentinel reads the last 40 lines of its log since the start inside it (the
  journal; without one, the system log or the kernel's) every five seconds and draws them as a picture in
  the look of a console, the newest line at the bottom. It sits in the running test's card and stays with
  the run like a VM's last screen (admins only). The picture is text only: colour codes and control
  characters are dropped, and nothing in it can run or load.

### Changed

- **The run diagram no longer draws restore tests that are held back.** Dozens of tests wait for the same
  datastore at a time; their bars said nothing there and hid what runs. The lane "Restore tests" shows the
  tests that ran; why a test waits stays on the restore page, the decisions stay in the table below.

## [v4.54.6] - 2026-12-21

### Changed

- **The restore helper takes its fallback network off the test network once the guest is known elsewhere.**
  When the guest's agent names its addresses, or the helper hears one, and none of them lies in the fallback
  network the helper offered over DHCP, that network's address and the DHCP server leave the helper's leg:
  the guest did not take it, and only the address in the guest's own subnet is left to speak from. A guest
  that took the DHCP address keeps it, and nothing changes while no address is known.

## [v4.54.5] - 2026-12-21

### Fixed

- **A restored guest without a default route never answered the restore test** (no ARP, so no ICMP and no
  port either): a container, whose gateway the restore removes. The helper reaches a guest in its own subnet
  from a /32 address, and asked its ARP question from the test network's fallback address instead, because
  `arp_announce=2` looks for an address whose subnet holds the guest. A guest with a default route answers
  that stranger, one without cannot. The question now comes from the address the probe itself is sent from.

## [v4.54.4] - 2026-12-21

### Fixed

- **A restored container that tags a VLAN itself was never heard.** PVE takes no VLAN ranges in a
  container's network line, so its port on the test network carried the test VLAN only, and the helper was
  not asked what it heard from a container at all. The ports of the started container are now opened for
  every VLAN on the bridge itself, as the helper's port is, and the helper is asked for a container as for a
  VM: the address it heard, with its VLAN, is in the log, and it is the test's address when the container's
  config names none.
- **Waiting restore tests stood without their reason for about half a minute after an app start**, until
  the queue had asked again. The reasons of the last pass are kept in the database and shown until there is
  a fresh answer (five minutes at most).

## [v4.54.3] - 2026-12-21

### Fixed

- **The network diagnosis of a failed restore test said nothing about a restored container.** It asked the
  container's NIC with the VM command ("no NIC configured") and read the VLAN table of the whole host, cut
  off before the test network's ports on a host with many. It now reads the container's own config, whether
  it runs and which addresses its interfaces carry inside (an interface like `eth0.100` is a VLAN the
  container tags itself), and the VLAN table of the test network's ports only.

## [v4.54.2] - 2026-12-21

### Changed

- **Tidied, no change in behaviour.** A running task's tooltip lines are built once per poll for the PBS
  and its datastore instead of twice. Removed ten definitions nothing referred to any more (among them the
  old embedded probe script and unused mode lists). Docs: the running verify's card for one snapshot and
  for a group, in German and English.

## [v4.54.1] - 2026-12-21

### Fixed

- **The running verify's card, four details.** One snapshot before or ahead is said in the singular. A
  snapshot with a single volume gets no volume row that repeats the line above it. An amount that rests on
  the estimate made at the start is shown at two significant figures ("≈ 360 GiB"), so it does not look
  measured. The ring around a datastore fills only from a pace the log measured, not from that estimate.

## [v4.54.0] - 2026-12-21

### Changed

- **The running verify's card, tidied.** A snapshot's volumes: the one being read names when it will be
  through, the ones ahead how long they will take at the pace measured; sizes and rates are exact and binary
  (TiB, MiB/s) like the datastore's line above them and the PBS log. The snapshot's date stands only where
  the line above does not name it. A group's snapshots stand in the order PBS takes them: how many were
  through before, the last five with what was read, the one being verified, how many are still ahead.
- **The ring around a datastore shows the share of a single snapshot's verify** (its volumes), not an empty
  turning ring.

## [v4.53.6] - 2026-12-21

### Fixed

- **A group's verify no longer pretends that every snapshot is read in full.** PBS reads a chunk once per
  task: only the first snapshot costs its size, each later one only what is new in it. The card now counts
  the group's snapshots (as the ring), names the pace last read and the group's end, and lists the snapshot
  being verified and the last five through with what was really read and how long it took. No share of a
  snapshot is guessed from its size any more.

## [v4.53.5] - 2026-12-21

### Fixed

- **"Gesamt" of a group's verify is the whole group**, as the ring around the datastore: how many of its
  snapshots are through, the share of the one being read counted in ("≈ 76 % · 27 von 36 Sicherungen
  geprüft"), with the group's end. The snapshot being read has its own line with its share and end. Before,
  "Gesamt" showed only that one snapshot and started again at 0 with every snapshot.

## [v4.53.4] - 2026-12-21

### Changed

- **A group's verify names the snapshot it is at** (its date, "2nd of 5 in this run") and, from its second
  snapshot on, reckons with the pace it measured on the one before instead of an estimate from earlier runs;
  the end it names is then this snapshot's.
- The line with what the whole PBS receives over the network is gone again: it sums every task on the PBS
  and says nothing about one verify. The datastore's own read rate stays where a PBS records one.

## [v4.53.3] - 2026-12-21

### Changed

- A running verify's card marks estimated amounts with "≈" (the share and what is through while a volume
  is still being read), and says what the PBS itself measures right now: the read rate of the datastore's
  disk from its load graph, or, for a datastore without one, what the whole PBS receives over the network.

## [v4.53.2] - 2026-12-20

### Fixed

- **A backup group stood without its guest's name for the first minutes after an app start** ("vm/100" in
  the tooltip of a running verify). The names come from the places the last observation saw, and there is
  none before the first one. Those places are now kept in the database and read until the first observation.

## [v4.53.1] - 2026-12-20

### Fixed

- **A verify whose first volume is still being read no longer says "0 %".** The log gives a pace only once
  a volume is through. Until then the share follows the estimate made at the start, marked as estimated;
  where that estimate is missing or over, the bar moves without a figure ("no volume through yet").

## [v4.53.0] - 2026-12-20

### Added

- **A running verify shows its volumes.** The tooltip of a verify of one snapshot (its bar in the Run tab,
  the datastore, the PBS symbol) lists every volume with a meter: through (size, duration, pace), being
  read (estimated share) or still ahead (size). Above them the whole snapshot's share, the pace (volume
  size per second and what the PBS reads from the datastore for it), the count of bad chunks and the end
  extrapolated from the volumes already through. The figures come from the task's log and the snapshot's
  file list on the PBS; the estimate made before the start no longer stands beside them.
- Tooltip texts can carry a meter (`⟦42 run⟧` at the start of a value) and a section line (`§ name · note`).

### Fixed

- **The running restore test's display moved sideways when "VM arbeitet" and "VM ruhig · Prüffenster" took
  turns**, on the start page and the restore page. The words have a fixed width now.

## [v4.52.7] - 2026-12-20

### Changed

- **A busy datastore is judged once per pass of the restore queue.** Many guests hang on few datastores:
  once one waiting test learns that its datastore is busy (GC, verify on a slow one, maintenance, pause),
  every other scheduled test reading it is passed over with the same answer. A test that has waited twelve
  hours, a prune of the guest's own group and manual tests are still judged on their own.

## [v4.52.6] - 2026-12-20

### Fixed

- **Minutes of idle time between two restore tests, again after every app restart.** The queue now learns
  each waiting test's source datastore from the host's PBS storages (read once per pass) and asks the
  conductor before it asks anything about the test's backups. v4.52.1 only skipped tests it remembered as
  held, and a restart forgot them. The host's storages, their content and its free resources are read once
  per pass instead of several times per waiting test; the log says how long the pass took to find the start.

## [v4.52.5] - 2026-12-20

### Fixed

- **The checks of a running restore test moved sideways whenever the guest's write rate changed its length**
  ("4 KB/s", "540 KB/s"), on the restore page and the start page. The rate has a fixed width now.
- **Four tooltip headlines** name their subject: the VLAN field, "Hochverfügbar (HA)", "Garbage Collection"
  (without the button's words) and, in the diagram, "PVE-Backup", "Sync" and the route or sync job.

## [v4.52.4] - 2026-12-20

### Changed

- **Every tooltip of more than one line has a short headline** with a round mark in the colour of what it
  says (green, amber, red, else neutral). The headline is the one the element names (`data-tooltip-title`),
  the first line when it is short, the subject before a value ("Datastore pbs | store", a day), or what
  stands around the element: the column's heading, the field's or box's name. A sentence is never a
  headline. Long one-line explanations get the name of their field as the headline too.

## [v4.52.3] - 2026-12-20

### Fixed

- **A datastore's tooltip was laid out three ways, depending on the length of its name.** A first line that
  names a place before its value is now always the headline, with the value as the first line below.

## [v4.52.2] - 2026-12-20

### Changed

- **The result card of a restore test leaves out an address nothing answered on** when another address
  answered (the fallback beside the guest's real one). With no answer at all the rows stay.
- **A guest agent that is not running is said in words** ("der Gast-Agent läuft in der VM nicht") instead of
  the host's API error.

## [v4.52.1] - 2026-12-20

### Fixed

- **Minutes passed between two restore tests while many queued tests waited for a busy datastore.** Before
  each start the queue asked the restore host for the backups of every waiting test ahead of the one that
  could start. A test the conductor holds is now asked again from what is already known, without that
  lookup (the full question is repeated every 30 minutes).

## [v4.52.0] - 2026-12-20

### Changed

- **Every tooltip is laid out.** Several lines get a headline, "label: value" lines stand as an aligned pair
  with the value in bold, list items keep their bullet, an address is set in monospace, a status word (ok,
  failed, never, overdue) takes its colour, and the tooltip of a link or button ends with what a click does.
  One line of several " · "-separated pairs is laid out as those pairs. The browser's own delayed titles are
  shown the same way, at once. On a wide element (a table row) the tooltip appears at the pointer.

### Fixed

- **The line under a queued restore test named a guest in a namespace without its name** ("vm/100" alone).
  The task spells its namespace "ns/a"; the name is now looked up under "a", and the place shows the namespace.

## [v4.51.4] - 2026-12-20

### Fixed

- **The restore page lost its host graphs while a queued test showed what it waits for** (since v4.51.0). The
  storage graph, or the whole row with RAM, disk and network, was missing until a reload at a moment without
  such a note. A page rendered while the host gave no answer now reloads once the host has one.

## [v4.51.3] - 2026-12-20

### Changed

- **The line under a queued restore test is short.** An hourglass, the task it waits for and its guest as
  chips, the place and the time ("bis ≈ 22:30" or "seit 20:27"); the whole sentence is the hover. The long
  sentence had taken the room of the other columns.

### Fixed

- **The buttons in a box's top border had a lighter patch above the border.** Their backing reached above the
  box; it now starts at the border line.

## [v4.51.2] - 2026-12-20

### Fixed

- **The restore runs table stuck out of its box at the right.** The line under a queued run that says what
  it waits for did not wrap and set the table's width. It wraps now.
- German: "Screen der VM" instead of "Bildschirm der VM".

## [v4.51.1] - 2026-12-20

### Changed

- **"Recognised backup places of the restore server" is laid out.** One box per storage with its name in the
  border and the number of guests at the right, the place as "PBS | datastore | namespace", the guests as
  chips under their cluster (named once instead of before every guest). Below it only the places no
  storage of the restore server leads to; the known ones stand in the boxes.

## [v4.51.0] - 2026-12-20

### Changed

- **A queued restore test says what it waits for and until when.** Instead of "slow and already busy" the
  line names the task that holds the datastore, with its guest, and the end its own log tells (a GC, a
  verify): "Wartet voraussichtlich bis 22:30 auf Verify NAME vm/103 auf pbs-a | store-a". Where no end can
  be told (a pull, a backup), it names since when that task runs.
- **The hover over a finished restore test's result is a laid-out card.** The result as a coloured head,
  one row per probed address with a chip per check (green or red, with the time of its first answer), the
  address nothing answered on set quietly, then the notes with their labels; a replaced CPU model or EFI
  disk stands out in amber, an error's reason in its own block.

## [v4.50.2] - 2026-12-20

### Fixed

- **The restore test after a cancelled one failed with "CT … already exists".** The cancelled run's end
  freed the queue although its helper was still on the host: the teardown took a failed look at the host
  for "nothing there", and a failed destroy was only logged. A run now ends only when the host's own
  guest list no longer shows its test guest and helper; a guest still listed is destroyed again.

## [v4.50.1] - 2026-12-20

### Fixed

- **A restore test that an app restart interrupted during the copy started its guest unjudged.** The run
  resumed after the restart knew nothing of the backup's config any more, so a custom CPU model stayed
  `kvm64` and an unfit EFI disk stayed in place. The resumed run reads the backup's config again before
  the guest's start.

## [v4.50.0] - 2026-12-20

### Changed

- **A backup whose EFI disk does not fit its config no longer ends the restore test.** The test guest gets a
  fresh EFI disk in the config's format before its start, as an admin would give it by hand, and is then
  tested as usual. The run's tooltip names the finding and that the real VM needs a new EFI disk too.

## [v4.49.1] - 2026-12-20

### Fixed

- **A guest with a custom CPU model the restore host does not know started as `kvm64` all the same.** The
  model was looked up in the restored guest's config file, but PVE writes that file anew at the end of the
  restore and the unreadable line is gone by then. The model is now read from the backup's own config.

## [v4.49.0] - 2026-12-20

### Added

- **A restore test names a backup whose EFI disk does not fit its config.** The config names one firmware
  format (`efitype`), the saved EFI disk has the size of the other (128 KiB for 2m, 528 KiB for 4m). An
  older firmware may run on that, a newer one hangs before its first picture. The test ends at "check
  backup" with the reason instead of as a guest without a picture for half an hour.

## [v4.48.1] - 2026-12-20

### Fixed

- **A guest with a custom CPU model hung in its firmware in the restore test.** The model is defined on the
  source cluster only; the restore host could not read the `cpu` line, dropped it and started the guest as
  `kvm64`. Such a guest now starts with `host`, and the run's tooltip says so. A standard CPU type, or none
  at all, is left as it is.

## [v4.48.0] - 2026-12-20

### Added

- **Restore server: how many chunks a VM restore loads at once, and on how many threads.** Two optional
  settings pass `PBS_RESTORE_FETCH_CONCURRENCY` and `PBS_RESTORE_MAX_THREADS` to the restore (empty: the
  host's default, 16 / 4). Needs libproxmox-backup-qemu0 1.5.2 (PVE 8) or 2.0.1 (PVE 9) or later; the
  restore's task log names the values in effect. Containers have no such setting.
- **The last screen picture of a restore test is linked at the VM too**, in the list of its restore tests on
  the cluster page (as on the restore page, for admins).

### Changed

- **The running restore's card on the restore page is laid out anew**, like the one on the dashboard: guest
  and phase in a head row with the clocks beside the cancel button; below it progress, size and disks; then
  the guest's live block across the card (state, CPU, checks, the screen at its right). On a narrow window
  the screen picture lay over the checks.

## [v4.47.3] - 2026-12-20

### Fixed

- **A restore test waited for the restore test that had just ended.** On a slow datastore the next test
  from the same datastore was held as "slow and already busy" and skipped, because the ended test's read
  task was still in the last observed state. The read task of a test that has ended no longer counts.

## [v4.47.2] - 2026-12-20

### Fixed

- **The VLAN detection never heard a tagged guest.** The helper's port was to carry every VLAN through the
  container's network setting, which takes single VLANs only: PVE refused the ranges, and the helper was
  made without them. The running helper's port is now opened for every VLAN on the bridge itself. When that
  fails, the run's agent note says why.

## [v4.47.1] - 2026-12-20

### Fixed

- **The timeline showed a deleted restore test as still waiting.** A held test's bar ran on to "now" until
  its run started or ended; a run that was deleted (or left the queue otherwise) never did either. Such a
  wait is now shown at its moment only, says that its run was deleted, and names the guest.

## [v4.47.0] - 2026-12-20

### Added

- **A restore test finds the VLAN a guest tags itself.** A firewall with its WAN on a tagged interface was
  only reachable when its VLAN was entered in the VM's restore settings. Without an entry the test network's
  ports of the VM and of the helper now carry every VLAN; the helper hears the VM's ARP packets with their
  tag, makes itself an interface in that VLAN and probes the VM over it (DNS refusal and time answer work
  there too). The run's tooltip names the VLAN with the address heard. An entered VLAN still wins and goes
  the way it always did; a restore host that refuses the trunk gets the ports without it.

## [v4.46.0] - 2026-12-20

### Changed

- **DNS refusal and time answer are on for every restore test; the switch per VM is gone.** On the isolated
  test network no VM ever reaches a name or time server, so there is nothing to choose. The run's tooltip
  still counts the answered name lookups and time requests.

## [v4.45.3] - 2026-12-20

### Fixed

- **A page left open across an update no longer runs old scripts.** Scripts and styles were already linked
  with the build's version, so a loaded page got the current ones; a page that stayed open kept the old
  ones while its live updates came from the new build, and showed them wrongly until a reload. Every answer
  now names its build, and a page made by another build loads itself anew, waiting while someone types or a
  dialog is open.

## [v4.45.2] - 2026-12-20

### Changed

- **The running test's display no longer jumps.** On the restore page its two clocks stand at the card's
  right above the cancel button; their width changes every second and pushed the block's lines around. The
  VM's screen has a black place of fixed shape from the start, so nothing moves when the first picture
  arrives, and the picture is taken every 5 seconds instead of every 10.

## [v4.45.1] - 2026-12-20

### Changed

- **The running restore's disk bar names the target storage.** It named the storage the disk lies on in
  production, which does not exist on the restore host. Now each disk shows the storage it is restored to; a
  guest spread over several storages shows each disk's own (recorded with the run).

## [v4.45.0] - 2026-12-20

### Added

- **The DNS refusal switch also answers time requests.** A VM that sets its clock at boot waits for a time
  server nobody plays on the isolated test network. With the switch on, the helper answers NTP requests that
  reach it with its own time, in the asked server's name. This helps where the VM has its time server entered
  as an address; a server entered by name is refused like every other name. The run's tooltip counts the
  answered time requests.

### Fixed

- The translated tooltip changed a word inside a quoted API path ("network-get-interfaces").

## [v4.44.0] - 2026-12-20

### Added

- **DNS refusal for a restore test (switch per VM, off by default).** On the isolated test network a VM's name
  lookups run into their timeout; a firewall resolving its VPN peers at boot waits minutes. With the switch on,
  the helper container stands in for the VM's gateway on the test network (it answers the VM's ARP question
  with its own card) and answers every DNS query that then arrives at once with "no such name". Nothing else
  is answered and nothing leaves the sandbox; questions about the VM's own address stay unanswered, so there
  is no address conflict. The run's tooltip says how many lookups were answered.

## [v4.43.1] - 2026-12-20

### Fixed

- **Overview: the running test's block was torn apart until the first refresh.** The VM's screen was a link
  inside the link that wraps the whole box; a browser splits such a page, so the block lost its layout and
  the box its spacing. The picture is no link element any more; a click still opens it.
- **Restore page: the running test's block has room.** While the test runs it takes the width beside progress
  and size, with the VM's screen at its right instead of below in a narrow column.

## [v4.43.0] - 2026-12-20

### Added

- **The running restore test shows the VM's screen.** Every 10 seconds while the restored VM boots and is
  probed, its console is taken as a picture (QEMU monitor on the restore host, fetched over the existing SSH
  connection) and shown on the running test's card, on the overview and on the restore page. The last picture
  stays with the run and opens from the list, so a test that did not pass shows what the VM was doing
  (installing updates, a login screen, a stop error). Admins only; containers have no screen.

- **A passed run can be deleted by hand** when the same VM passed again later in the same month (✕ on the
  run, admins, audited). "Delete all" and the automatic deletion leave passed runs alone.

- The status tooltip of a restore run is translated: the result word and the notes on the guest agent, the
  address heard and the VM's work were shown in English whatever the language. Old runs read the same; what
  the host or the guest said stays in the original.

### Changed

- Reports: the heading reads "what Backup Sentinel ran" instead of "… ran itself" (German: without "selbst").

## [v4.42.2] - 2026-12-20

### Fixed

- **A run that started right after another could fail with "CT … already exists".** Deleting a guest is a task
  on the restore host; the vmid stays taken until it has ended. The teardown did not wait for it, and the next
  run, which reuses the same vmids, was refused its helper container. Destroying a guest now waits for the
  delete task and until the host no longer lists the guest.

## [v4.42.1] - 2026-12-20

### Fixed

- The running test did not say where its address came from when the helper had heard it on the test network:
  the live block left the line out. It now reads "address heard on the test network (ARP)".

## [v4.42.0] - 2026-12-20

### Added

- **A restore test finds the VM's address without a guest agent.** The helper container listens to the ARP
  packets on its sandbox leg and keeps, per network card of the restored VM, the address the VM itself uses:
  every IPv4 host says it when its card comes up and whenever it looks for its gateway. While the guest agent
  reports nothing, the test probes that address instead of only the DHCP fallback — so a VM with a fixed
  address whose agent did not start (seen on freshly restored Windows guests) is tested without entering its
  IP by hand. The agent's answer still takes precedence once there is one. The helper sends nothing for this
  and never listens on the management leg. The running test shows "address heard on the test network (ARP)".
  The helper template is rebuilt with the app image and uploaded on the next run.

## [v4.41.1] - 2026-12-20

### Fixed

- The running restore read "48 GB read · 40 GB in use": Proxmox's read figure counts the position on the disk,
  empty stretches included, so it stood above the data there is. Where the snapshot index is known the line
  now reads the data restored of the data in use ("38 GB of 40 GB").

## [v4.41.0] - 2026-12-20

### Changed

- **A restore test passes once every check has answered, in whichever round.** Until now all checks had to
  answer in the same probe round. A loaded guest answered one port in time (2 seconds per connection) and
  missed another, round after round with changing ports, and the test went on although every service had
  answered. The rounds are judged together now: a check that answered once stays answered, with the time of
  its first answer. A service that fails again afterwards is not noticed.
- The running test's chips no longer jump between green and waiting from round to round.
- The query for the guest agent's address waits up to 8 seconds instead of 3. Proxmox needs about 3 seconds to
  report that the agent is not running; the query was cut off just before and only read "timed out", so "agent
  not running" and "agent busy" could not be told apart. While the agent does not answer, a probe round can
  take 8 seconds instead of 5.

## [v4.40.1] - 2026-12-20

v4.40.0 was not built or deployed either: static analysis still traced the query to two joined constants. Both
statements of the superseded-runs deletion are single literals now. v4.40.1 carries v4.39.0 and v4.40.0.

## [v4.40.0] - 2026-12-20

v4.39.0 was tagged but never built or deployed: its pipeline stopped at a static-analysis finding (a query put
together from two constants in an f-string). The query is one constant now; v4.40.0 carries v4.39.0's changes.

### Changed

- **A restore's percent and finish time count the data, not the disk size.** Proxmox reports progress against
  the full size of each disk; empty stretches are skipped in seconds, so a disk a third full crawled to 28 %,
  jumped to 98 % and the finish time was far off. Before a VM restore Backup Sentinel now reads the snapshot's
  index files from the PBS (one digest per 4 MiB chunk, every empty chunk the same one) and keeps per disk which
  stretches hold data. Percent and finish count the data restored so far against all data; the running restore
  shows how much is in use. The finish time is worked out from the start of the copy, no longer from the start
  of the run (helper and checks copy nothing).
- The profile is checked while the restore runs: Proxmox reports the zero bytes it skipped, and a profile that
  does not fit them is dropped — the display then counts against the full size, as before. The same holds for
  containers, a PBS that is not registered, or a token that may not read the datastore (role DatastoreReader, as
  for the space figures). In an encrypted backup the empty chunk's digest is keyed; there the digest the index
  repeats most often is taken, and the restore's zero count confirms it.

## [v4.39.0] - 2026-12-20

### Added

- **What the restored VM is doing, live.** While a restored guest boots and is probed, the running test shows:
  *VM working* (the test waits, 30 minutes from the start at most) or *VM quiet · probe window* with the time
  left, the time since the start, the CPU load as a ring and the write rate, where the guest agent stands (not
  running yet, reports no address, reports an address), and every check — green with the time of its first
  answer, dashed the ones still waited for. On the dashboard it is a row of its own across the restore box, on
  `/restore` part of the running test's card. It replaces the countdown and the list of green checks.
- **Deleting superseded runs.** A run that did not fully pass (failed, error, cancelled, limited) is superseded
  once the same guest passed a fully green test later in the same calendar month. An admin deletes such runs on
  `/restore`: one with ✕ in its row, all with *✕ n* in the heading, or automatically (*✕ auto*): then every
  fully green test takes the guest's superseded runs of the month with it. A partly passed run's test record
  goes with it; every deletion is in the audit log.

## [v4.38.0] - 2026-12-20

### Changed

- **A restore test waits for a guest that is working.** The probe window (5 minutes unless set per VM) is now
  the wait for a guest in which nothing happens. While the guest is measurably working — the restore host
  reports at least half a CPU core in use or 1 MiB/s written — the window starts anew with every pass; 30
  minutes after the start command the test ends whatever the guest does. Seen live: Windows guests that
  finished installing updates on the first boot of the restored copy answered nothing for longer than the
  window and failed on the fallback address. The running test's card says *VM still working*, and the status
  tooltip of a run says until when the guest worked and with which figures.

## [v4.37.0] - 2026-12-20

### Added

- **When each check first answered.** A restore test records, for ICMP, ARP and every TCP port, how long after
  the VM's start command the check first answered. The time stands behind each green check ("48 s", "1:36") in
  a guest's restore tests, in the dashboard's recovery evidence, in the status tooltip and in the NIS2 report.
  Recorded from this version on; earlier runs stored only the last result of each check.
- **What the guest agent said.** Without a fixed probe IP the test learns the restored VM's address from its
  guest agent and probes only the fallback address until then. A run now records when the agent first reported
  an address, or, if it never did, how often it was asked and its last answer in the server's words: no answer
  within the limit, or every interface with its MAC and addresses and why none counted (MAC not in the VM
  config, only a self-assigned address). It stands in the status tooltip and leads the log of a test that did
  not pass. Until now such a test showed the fallback address and nothing about the agent.

## [v4.36.0] - 2026-12-20

### Added

- **What a pull copied.** The table of the run and the hover of the bar name the size an ended pull of Backup
  Sentinel transferred (the sum of its volumes by the task log), in brackets like a GC's freed space. *0 B*
  says that PBS found nothing new to pull.

### Fixed

- **A guest that becomes due by its settings is queued at once.** The restore queue was filled only at the start
  of a pass, and no pass starts while a restore runs. A cadence shortened on several guests one after the other
  started the first guest's test; the others were not queued until the next hourly pass. Saving a guest's
  restore settings now queues it right away when it is due with them, also while a restore runs, and a pass
  looks once more for due guests when its drain ends.

## [v4.35.1] - 2026-12-20

### Fixed

- **The pull owed after an empty one really starts.** Since v4.35.0 the plan owes a pull again when the last one
  copied nothing and a source snapshot became pullable after it. The executor's own guard against a second pull
  in one cycle did not know that rule and refused the start every minute ("already pulled in this cycle"). It
  now counts an empty pull as the observation does.

## [v4.35.0] - 2026-12-20

### Added

- **Week view of the run timeline.** The switches above the timeline now say how much time they show: *6 h*,
  *24 h*, *36 h* (the usual window, until now "all") and *7 d* - the last seven days and the next twelve hours,
  loaded on the click and kept across the refresh and the next visit. The axis of the week has a tick at midnight
  and at noon, a row keeps five times the bars, and the table below shows the same period.
- **Night and pull windows behind the bars.** The cluster's night (start of the day to the end of the night, by
  the times that hold for this cluster: its own, else the app's) lies as a faint tint in the colour of the
  backups behind the lanes its backups run on. The pull windows of each offsite route lie in the colour of the
  pulls behind the lane of the datastore it copies into, each route by its own windows (else the app's); routes
  with different windows into one datastore share the lane's height. The tooltip names the window's real start
  and end.

### Fixed

- **A pull that copied nothing no longer uses up the week.** One pull per guest per cycle is the rule, and the end
  of a successful pull marked the cycle done - also of one whose log says "no new data to pull". Seen with a
  guest that keeps a single snapshot: the pull ran between the evening's backup and its verify, the new
  snapshot was not verified yet and the one before was pruned, so nothing was copied and the copy stayed two
  weeks old with a verified snapshot waiting at the source. Such a pull now stands for the cycle only until a
  source snapshot becomes pullable after it (taken or verified later); then the pull is owed again. Its few
  seconds are no longer taken as the estimate of the group's next pull.

## [v4.34.1] - 2026-12-20

### Fixed

- **No second GC right after the first.** A garbage collection (or verify) Backup Sentinel started keeps its slot
  for up to five minutes after it ended, until its result is recorded. Those five minutes started at the first
  tick the task was not listed as running, also at a tick in which its PBS did not answer at all; after one such
  tick in the middle of a long GC nothing held the slot at its end, and the same minute started the next GC, which
  could free nothing. Now only a tick that read the PBS counts, and a task seen running again starts anew.

## [v4.34.0] - 2026-12-20

### Added

- **What a GC freed.** An ended garbage collection started by Backup Sentinel shows in the table of the tab *Run*,
  in brackets, the space it freed as PBS counted it and, where there is any, what becomes free only after PBS's
  24-hour grace (chunks unused but not removable yet; a later GC takes them). The hover of the GC's bar in the
  timeline says the same. The numbers are read once when the GC ends: the exact counts of the datastore's GC status
  while it is still that run's, else the summary at the end of the task log. GCs of the last 35 days are filled in
  as far as PBS still tells; where it does not, nothing is shown (migration 56, `conductor_tasks.gc_removed_bytes`
  and `gc_pending_bytes`).

## [v4.33.0] - 2026-12-17

### Added

- **GC now.** The dialog of a datastore Backup Sentinel conducts (active) has a box *Garbage collection* with the
  last GC, the earliest next one and the button *GC now* for admins. A click makes the GC due at once instead of
  after its interval and changes nothing else: it starts as soon as the datastore is idle (no backup, sync, verify,
  restore test or prune), still waits for an interrupted pull into the datastore and for the back-off after a
  failed GC, and stop, pause and PBS maintenance hold it as before. The box says what the request waits for and
  lets an admin take it back; a request expires after 24 hours, and a GC that already runs is never aborted. The
  datastore's tooltip in the diagram names the request. Requests and withdrawals are in the settings audit log
  (`conductor.gc_now`; migration 55, `conductor_datastore.gc_requested_at`).

## [v4.32.0] - 2026-12-16

### Added

- **Back up now.** In a cluster whose backups Backup Sentinel conducts (active), a guest's expanded row has a box
  *Backup* with the button *Back up now* for admins, meant for the backup before an update. The dialog asks whether
  the backup runs now or in the coming night (the question is dropped while the night window is open), for how many
  days the snapshot stays protected (preset 7, or no protection) and for an optional comment. The request is queued:
  the planner starts it before every other backup that is due, and every rule of the run still applies (one backup
  per node, the slots at the datastore, stop, pause, maintenance, a locked guest); *now* skips the night window only.
  The box shows what a request waits for, lets an admin withdraw it while nothing runs, and afterwards shows the
  date, the comment and until when the snapshot is protected. Backup Sentinel removes the protection after the
  chosen time, on the offsite copy as well; *End protection* ends it at once. The comment is written as a second
  line into the snapshot's notes. A request *now* expires after 24 hours, one for the night with the end of the
  night window; a failed or expired request is notified (two new notification types) and not repeated by itself.
  Protection and comment need the guest's target datastore to be active. Requests, withdrawals and ended
  protections are in the settings audit log (migration 54, `conductor_backup_requests`).

## [v4.31.1] - 2026-12-15

### Fixed

- The notification *backup target unreachable* was a false alarm after a single request to a PBS that got no
  answer: all target datastores of that PBS were announced as "not reachable tonight, its guests are not backed
  up", although the night ran through. It is now sent only after a target has not been observed for 15 minutes
  without a break, once per target in 24 hours. The message names the reason (the server's own words) and since
  when, and says what holds: nothing is started there until it answers again, and it is asked every 5 minutes.
  The bare date at the end of the message is gone.
- A PBS whose list of running tasks does not answer is asked once more in the same cycle before its datastores
  count as unknown for five minutes.

## [v4.31.0] - 2026-12-15

### Added

- A guest's offsite copy can have a retention of its own. The guest's backup settings (its expanded row) show a
  second row *Retention offsite* below *Retention*, for guests with an offsite copy. Empty means the default: the
  offsite retention of the namespace the route copies into, shown in grey. Values of its own replace the default
  whole. Until now a guest's own retention applied to its backup target only (migration 53,
  `vm_policies.c_retention_offsite`).
- The guest table marks a guest with a retention of its own: a small clock symbol behind the backup target and
  behind the offsite target (in the column's symbol form at the lower right of the symbol). The tooltip names the
  own values and the default they replace. The symbol is shown also when the own values equal the default.
- A duplicate VM ID is warned of: when a guest of another cluster with the same VM ID backs up or copies into the
  same namespace, both guests carry a warning sign in the guest table and the tab *Readiness* names it as a note.

### Changed

- A group that two guests share (a duplicate VM ID in one namespace) is pruned. Until now it was left out
  whenever the two retentions differed, so it grew without anyone seeing it. It is now pruned by both rules with
  the stricter value: per keep option the smaller one, over the options both rules have; without a common option
  the rule that keeps less applies. **This deletes snapshots in such groups that were kept until now.** A rule
  that cannot be resolved still gives no retention.
- Where a namespace is set to *do not prune*, the retention fields of a guest's form are locked and show in grey
  what would apply otherwise (before: empty, without grey values).
- The takeover preview of a datastore counts a guest's own offsite retention in the namespace its copy lands in.

## [v4.30.2] - 2026-12-14

### Changed

- Run tab: the verify chip no longer counts a group as failed for as long as a failed snapshot exists. Once a
  newer snapshot of the group is verified, the guest has a verified backup again: the group counts as current
  by the normal rule (as the guest list has shown it all along), and the chip is no longer red. The failed
  snapshot is verified again after seven days; from then on the group is open since that moment.

## [v4.30.1] - 2026-12-14

### Added

- `deploy.sh` ends with a check of its own: it lists the release images that are on the server and fails with a
  clear message if `:latest` or the running container is not the image of the release just deployed. (It takes
  effect one release later: a deploy runs with the `deploy.sh` of the release before.)

## [v4.30.0] - 2026-12-14

### Changed

- A release is built once and pulled, no server builds its image any more. `docker-compose.yml` starts the
  release image (`ghcr.io/wvogel/backup-sentinel:latest`, or the repository in `BSENTINEL_IMAGE`), so a plain
  `docker compose up -d` needs no build; `docker compose up -d --build` still builds from the checkout.
- `deploy.sh` pulls the image of the newest release tag before it touches the checkout, marks it `:latest`,
  starts with `--no-build` and removes the images of earlier releases. A failed pull changes nothing.
  `BSENTINEL_BUILD=true` keeps the build on the server (a fork with changes of its own).

### Added

- The public image `ghcr.io/wvogel/backup-sentinel` (`vX.Y.Z` and `latest`), pushed by the GitHub release
  workflow: the image the release's SBOMs describe.
- GitLab CI job `build-image` (stage `build`, before `deploy`): builds the image of a release tag and pushes it
  to the project's registry or to `IMAGE_REPOSITORY`, so an internal installation does not depend on GitHub and
  the deploy webhook is called only once the image is there.

### Upgrade

- The update to this version still builds on the server (it runs with the previous `deploy.sh`); from the
  next release on the image is pulled. With a registry of your own, set `BSENTINEL_IMAGE` in `.env` and log the
  server in to it before the next release. Without the entry the server pulls the public image.

## [v4.29.0] - 2026-12-13

### Added

- The tooltip of a datastore in the diagram says when its garbage collection last ended and when the next one
  starts at the earliest (the interval after the last successful run, the back-off after a failed one), that it
  is due and waits for an idle datastore, that it waits for an interrupted pull, or that one is running. Until
  now neither date was shown anywhere, so a GC that had not run yet could not be told from one that was held.
  The next GC is named only where Backup Sentinel starts it itself.

## [v4.28.5] - 2026-12-13

### Fixed
- A PBS's maintenance status named a running task in a namespace by its group alone (`vm/100`); the guest's name stands in front again.

## [v4.28.4] - 2026-12-13

### Changed
- Run tab: the table lists every row of the period shown instead of the newest 100, so a filter finds the older ones too ("Older entries not shown" is gone; the pages are turned in the browser as before).
- Places are written with bars throughout: the lines of a PBS's maintenance status read `PBS | datastore | namespace | guest` (a namespace as its name, not `ns/…`), and the source of a sync in the diagram always names its PBS (`← PBS | datastore | namespace`), also within one PBS.

## [v4.28.3] - 2026-12-13

### Changed
- A datastore is no longer named without its PBS (the same datastore name can exist on several): written as `PBS | datastore` in the reason a restore test waits or starts (restore page, Run tab, notification), the place of a restore test in the Run tab's table, the lines of a PBS's maintenance status, the targets and collisions in the Jobs tab, the tooltips of datastores and sync lines in the diagram, the running replication on the overview, the sync log and the "datastore almost full" notification.

## [v4.28.2] - 2026-12-13

### Changed
- Run tab: the actions in the *Action* head's filter list carry a checkbox in front of the symbol, like the places.

## [v4.28.1] - 2026-12-13

### Changed
- Run tab: the table's filter moved into the column heads. *Action* and *Place* open a list on a click (actions with symbol and text, places with a checkbox, several of each); a funnel marks a head with a choice made. The bar above the table is gone.
- The filter is kept in the browser per cluster and survives a reload of the page.

### Fixed
- With a single page left under a filter the pager stayed visible.

## [v4.28.0] - 2026-12-13

### Added
- Run tab: a filter above the table of decisions and tasks. One symbol per action (several can be pressed at once) and one place out of those the table names; for a sync both ends count. It covers all pages, the pages are counted over what is left, and it stays through the refresh every minute.

## [v4.27.0] - 2026-12-13

### Added
- *Verify: read threads* per datastore (the datastore's window, 1 to 32): how many chunks a verify reads at once. Empty keeps what applied so far: one on a slow datastore, else the PBS's own setting. The value goes before the slow datastore's one thread. A rule of thumb stands behind the *?*. It applies from the next verify on; a running verify is left alone.

### Fixed
- `read-threads` goes only to a PBS from 4.1 on (its version is read and kept for an hour). So far a verify on a slow datastore always carried it; an older PBS refuses the parameter, and the verify would not have started.

## [v4.26.6] - 2026-12-12

### Fixed
- The expanded row of a guest gone from the cluster had no volumes with their sizes; since v4.26.5 a running offsite sync opened the section there with the sync states alone. The volume bar now stands there as for every other guest (no restore settings: a deleted guest is not tested).

## [v4.26.5] - 2026-12-12

### Fixed
- The guest list did not mark a running offsite sync at a guest that is gone from the cluster, although its last backup is still pulled: the run and the diagram showed two pulls, the list one. The deleted guest's row now carries the mark and its volumes too.

## [v4.26.4] - 2026-12-11

### Fixed
- A verify that takes longer than a whole backup day started only as the first verify of a day; when a shorter one was due earlier that day, it waited for the next. It now starts whenever its turn has come, whatever its last result, and runs beside the backups if need be.

## [v4.26.3] - 2026-12-11

### Fixed
- A group with a failed verify and a newer unverified backup no longer waits for the next backup day when its verify does not fit before the night and a shorter verify already took the day's "longest first" place: its verify starts as soon as the datastore is free.

## [v4.26.2] - 2026-12-11

### Changed
- The disks of a running offsite pull stand in the order PBS pulls them (by the archive's file name, descending: tpmstate0, scsi3 … scsi0, efidisk0), so the row fills from left to right instead of in the guest's disk order.

## [v4.26.1] - 2026-12-11

### Fixed
- After a failed verify the group's next verify waited for the datastore's cadence (*verify every N days*), although a newer backup had come: the failed task itself had verified older snapshots OK, so the group counted as verified just now, and the guest stayed at "verify failed" for days. A group whose newest verification result is a failure and that has a newer unverified backup now has its turn at once.

## [v4.26.0] - 2026-12-11

### Changed
- Pulls of a route start with the oldest offsite copy (by day; a guest without a copy before all) instead of the shortest pull; among copies of one day the shortest goes first, and interrupted pulls still come before everything. A window too short for every pull no longer leaves the same guests behind each time.

### Fixed
- An offsite copy on a PBS an active route pulls into was marked stale after 7 days, although a route copies every guest once per weekly cycle: when a cycle began, every guest whose turn had not come yet was shown as stale. (Until v4.25.0 the foreign weekly sync jobs on that PBS gave it 9 days; they are deleted since.) The window now follows the cycle: a copy is current while its snapshot is not older than the start of the previous cycle minus two days, so a guest is stale only when the previous cycle did not copy it.

## [v4.25.2] - 2026-12-11

### Fixed
- A group whose verify failed was not verified again although a new backup of it had finished. A backup that was still running when the failed verify ended stood in the list PBS gave right after it, so its snapshot never counted as new and the group stayed at "nothing changed since". Now every finished snapshot made after the verify started counts as new - the verify took the group's snapshots when it started and has not read that one.

## [v4.25.1] - 2026-12-10

### Added
- Every release tag also becomes a GitLab release. Once its deploy went through, a job of its own (`release`) creates it, with the tag's section of this changelog as its notes - the same section the GitHub release takes.

### Changed
- The row heads of the Run tab's chart are laid out the same in every row: the place on its own line, its chips (*slow*, the verify share, the datastore's mode) always on the line below in one order, and the row's caption on the line of the name and the first bar. Before, a chip stood behind the name or below it depending on the name's length, and the caption was centred in a tall row. The name column is wider, so a long place no longer wraps.

## [v4.25.0] - 2026-12-09

### Changed
- No dead jobs on a PBS Backup Sentinel conducts. A job PBS never starts by itself any more kept showing its last run there, old or failed. On an active datastore every foreign prune job that is disabled or has no schedule and every foreign verify job without a schedule is now deleted - right after the takeover, and for datastores that are active already at the next tick; where an active route pulls into the datastore, also every foreign pull sync job without a schedule. A job the takeover remembered stays remembered and *Hand back …* creates it again exactly as it was; a job that was off before is not created again (its configuration is in the audit log, `conductor.jobs_tidied`). A job with a schedule that is switched on is never deleted.
- One verify job of Backup Sentinel's own without a schedule stays per active datastore (`bs-vfy-…`): it never runs, its comment says that Backup Sentinel runs the verifies there. *Hand back …* removes it.
- Backup Sentinel's own pull slot jobs are deleted once they have been idle for 30 minutes; the next pull creates its slot job again.

## [v4.24.0] - 2026-12-08

### Fixed
- A pull that was begun is finished with the same snapshot. Between two nights of a large pull aborted at its window's end, Backup Sentinel's own verify at the source marked a newer snapshot; with `transfer-last=1` and `verified-only` PBS then began that one from its first volume, and a guest larger than a few windows never got through. While the unfinished snapshot of a pull lies at the target, the group is no longer verified at the source (as long as that snapshot is the newest verified one there), and it is pruned neither at the source nor at the target, whatever its retention says - for at most 14 days from the snapshot's time, on a route that is active or in dry run. The Run tab names the waiting verifies.
- The tooltip of a running pull no longer says that volumes an earlier pull fetched of an older snapshot are *not current* and only *matched* (v4.23.0). That was wrong: PBS skips only the complete volumes of the very snapshot it pulls and fetches every volume of another snapshot whole. The pace of a resumed pull still comes from the volumes the earlier runs fetched whole.

## [v4.23.0] - 2026-12-08

### Added
- A running pull says what earlier pulls left at its target, volume by volume. When a pull aborted at its window's end is resumed and PBS by then pulls a newer snapshot, the volumes transferred before are not lost (their chunks are at the target), but the tooltip counted all of them as open and none as at the target. It now tells the open volumes apart: *not current* (the target has an older snapshot's state, with its date; only what changed is fetched), *partly there* (the earlier run was aborted in it) and *not there*. A volume with an older state at the target is *matched* (*matching scsi5 · since …*), not pulled.
- What an ended own pull fetched is read from its log once and kept with the task (volume, snapshot, bytes, rate); the pulls of the last 14 days are read at the next ticks.

### Changed
- The estimate of a resumed pull: its pace comes from the volumes the earlier runs transferred whole (as long as this run has not fetched one whole itself), and once the first *not current* volume is through, the others of that kind count with the share of their size that one fetched.

## [v4.22.2] - 2026-12-08

### Fixed
- Tests: the restore queue's wait reasons and the banner's error states live in memory and are forgotten after every test. Run one after the other on one database (GitHub's CI), a reason left by an earlier test showed under a later test's run of the same id. No change in the application's behaviour.

## [v4.22.1] - 2026-12-08

### Added
- An error banner on every page, for every role, for as long as something in Backup Sentinel's own work is going wrong; it cannot be dismissed, and each line leads to where the state can be looked at. Shown there: restore tests that wait because their source cannot be read on the restore host (a disabled storage, a PBS that does not answer), a restore queue whose whole pass fails, emergency backup jobs that could not be moved (with the jobs and when they will start), and the emergency backup jobs, the emergency prune jobs or the run itself failing on every tick. Until now these stood in the log and, some of them, in one notification.

### Fixed
- Header and dashboard: restore tests that only wait in the queue no longer show the turning "restore running" symbol; waiting is a clock that stands still (tooltip *restore tests waiting*). The turning symbol of a running restore turns around the centre of its circle now; it wobbled.
- Restore queue: a test whose source cannot be read on the restore host (its PBS storage is disabled there, the PBS does not answer) no longer stops the whole queue. The error ended every pass, every 45 seconds, so the tests behind it never started either, and only the log said why. That test now waits and is asked again on each pass; the others run.
- Restore page: a queued test that did not start says why under its name - the storage disabled on the restore host, the source not readable, no free management IP, no room on the target storage, too little free RAM, or a performance test on its storage. Until now only the conductor's reasons were shown.

## [v4.22.0] - 2026-12-08

### Added
- Fleecing selects (cluster default, per node, per guest, the selection dialog) name the pool behind a storage id: `local-lvm | pve/data` for an LVM-thin storage, likewise the volume group of an LVM storage and the pool of a ZFS or Ceph one. PVE's disk views show the pool's name, the selects showed only the id, so the storage looked as if it were not offered. The pool is read with the storage list at the next sync; until then the id stands alone.

## [v4.21.2] - 2026-12-08

### Fixed
- Guest table: the opened details of a guest no longer grow wider than the table. The column auto-sizer set the details' cell to a single line like a column; with a long hint in it (the hourly cadence in the backup settings) the form fields and the whole table became as wide as that text, and the table dropped columns to make room. The details always wrap now.

### Changed

- Deploy: `docker compose down`/`up` run with `--remove-orphans`, so renamed or removed services no longer leave stale containers behind.
- Removed the per-project SAST override; Semgrep and Bandit are mandatory in the shared `it/ci-templates` template now.

## [v4.21.1] - 2026-12-08

### Fixed
- Run tab: the verify chip's tooltip no longer says a group is open since a time up to twelve hours ahead. A group's turn comes half a day before its full cadence; the tooltip counted the full days.

## [v4.21.0] - 2026-12-08

### Added
- Run tab: every datastore's lane shows its verify coverage - the share of the cluster's groups there that need no verify right now by the planner's own rule (whole percent, truncated). The chip is plain; it turns yellow when a group's verify is more than two days past its turn and red when a verification failed. Its tooltip names the groups that are open, with the guest's name and since when.
- Run tab: a datastore whose last successful garbage collection is two intervals old gets a warning chip (red from three). Its tooltip gives the last successful run, a failed attempt's next try, and whether Backup Sentinel starts it or the PBS's own schedule is to be checked. A GC that failed once or was aborted is no warning: the planner starts it again by itself.

## [v4.20.18] - 2026-12-08

### Fixed
- A pull's share of the line counts each direction on its own: the pulls into a PBS share its download, the pulls out of it its upload. Until now every pull at a PBS counted, so a pull out of a pull's target halved its line in the estimate although it runs the other way and costs it nothing. This also reaches the plan: a first pull's estimate (which decides whether it still fits its window) no longer doubles for a pull in the opposite direction. The limits on how many pulls run per PBS were per direction already.

## [v4.20.17] - 2026-12-08

### Fixed
- Run tab: the expected end of a running first pull no longer jumps by days while another pull runs at one of its two PBS. The line's share of that moment was laid over the pull's whole rest, so a neighbour of a few minutes doubled the time left, and the end fell back when it was through. A pull beside it now counts only for what is left of that pull (its tooltip says how many run beside it and what they add).

## [v4.20.16] - 2026-12-08

### Added
- Run tab: the tooltip of a running pull names what its expected end is counted from - the total time and its source (size at the line's share, the last pull, or the guess from the start), the time run already (with the runs aborted at a window's end), the volumes still open and those at the target already, and the rest by time and by volumes. An end that moves between two looks now shows which figure moved.

## [v4.20.15] - 2026-12-07

### Fixed
- Run tab: where a running pull's end cannot be worked out, no end is shown any more. Until now the guess stored at its start came back in those moments - a time that ignores the route's window - so the expected end still jumped after v4.20.14. A guess that fails is logged once with its reason (it was invisible at debug level).

## [v4.20.14] - 2026-12-07

### Fixed
- Run tab: a running pull's expected end jumped between two values from tick to tick. In the ticks whose state held nothing to estimate the pull from, the guess stored at its start was shown as it was - straight on from the start, across the hours the route's window is closed. That stored time is now counted like every other: less what earlier aborted runs did, less the disks already through or at the target, and only while the window is open.

## [v4.20.13] - 2026-12-07

### Fixed
- Offsite pull that goes on with a snapshot an earlier run left unfinished (the window closed on it): the disks that are at the target already were shown as "offsite pending" and counted again in the expected end, because the pull passes them without a log line. They are now read from the target's last listing of that snapshot (its index files): shown as done ("already offsite") and left out of the estimate.
- A guest migrated to another node since the last inventory sync: its backup was held every tick ("moved") until the hourly sync, and - first in its old node's queue - kept that node's other guests waiting. The node PVE reports at the live check before a start is now stored at once (for every guest of the cluster); the next tick plans the guest where it is.

## [v4.20.12] - 2026-12-07

### Changed
- Run tab, timeline: in a datastore's lane the backups of each node are on a line of their own (nodes by name, below verify, GC and the rest); the tooltip names the node. Before, backups of several nodes running side by side were stacked wherever there was room, up to six levels deep.

### Fixed
- Run tab, timeline: the dashed rest of a running sync is drawn only where its route's window is open - it stops at the window's end and goes on in the next window. The expected end already counted the open hours only, but the bar ran straight on across the closed hours to the right edge.

## [v4.20.11] - 2026-12-07

### Changed
- Run tab, timeline: a task that Backup Sentinel did not start (where it conducts that kind) is no longer a dashed outline but drawn in hard horizontal lines - every second pixel row in the kind's colour, the other clear; red when it failed. The legend and the texts say "lined" instead of "dashed". A running one keeps its moving hatch.

## [v4.20.10] - 2026-12-07

### Changed
- A daily emergency backup job whose guests all have their backup of this backup day from Backup Sentinel waits for the next evening (start + 2 h) instead of standing two hours ahead all night: there is nothing left for it to save. On 2026-12-07 the jobs that fired (v4.20.8) saved every guest a second time, two hours after Backup Sentinel had.
- The product is called Backup Sentinel everywhere: interface texts, notifications, documentation and the code's comments no longer say just "Sentinel". Texts Backup Sentinel wrote into PVE and PBS to mark its own jobs stay as they are.

### Added
- Notification "Emergency jobs are not moved" (priority 9): when Backup Sentinel cannot move an emergency job's schedule (PVE refuses or does not confirm it), it says so at once - which jobs, PVE's reason, and when they will fire - and once more when that time is less than two hours away. The older notification ("not moved for more than 2 days") gave neither reason nor time.

### Fixed
- A test that depended on the product's name not containing the word "Backup".

## [v4.20.9] - 2026-12-07

### Fixed
- Run tab, timeline: a backup of a PVE job that is not Sentinel's was drawn as still running after it had ended. PVE's job log gives a guest's duration only once the whole job is over, so every guest of a job with several guests stayed "running" until then. Such a backup is now drawn as over at its start, and its tooltip says that the duration follows with the job's log.
- Run tab, timeline: short backups were drawn far too wide (at least 0.3 % of the 36 hours, about 6.5 minutes) and with a gap that pushed backups following each other onto separate levels, so a job that backs up one guest after the other looked like many backups at once. The minimum width is now 0.02 % (about 26 seconds) and there is no extra gap.

### Security
- The logo for e-mails and the assets of the NIS2 report are fetched from `http(s)` URLs only (a `file:` URL in the configuration is refused).
- The hash in the emergency jobs' ids is marked as not security-relevant (`usedforsecurity=False`; the ids stay the same).
- Semgrep and Bandit (GitLab stage `security`) pass, and from now on a finding fails the pipeline instead of only warning: the remaining findings were read one by one and are marked in the code as checked (`nosemgrep`, `nosec`) - SQL whose column names come from fixed lists in the code and whose values are bound, the certificate fetch whose fingerprint is checked right after the handshake, paths on the restore host, the helper agent's listener.

## [v4.20.8] - 2026-12-07

### Fixed
- Since v4.20.1 every emergency backup job fired at its daytime fire time although Sentinel was alive: Sentinel sent the job's `notes-template` alone, PVE refuses that (`storage: missing property required by 'notes-template'` - it checks the request, not the stored job), and the push of that job ended there every minute, before its schedule was moved. The template now goes with its storage, and the schedule is moved first: nothing else a push wants to change on a job can keep it from that any more. The test PVE refuses the lone template as the real one does.

## [v4.20.7] - 2026-12-07

### Changed
- Python 3.15: the image is built on `python:3.15-slim` (3.15.2, pinned by digest), both CI pipelines lint and test on 3.15, the code targets 3.15. (The note in v4.20.2 that one pinned package had no wheel for 3.15 was wrong: all of them install.) pip in the image is pinned to 26.3 instead of the one the base image ships.

## [v4.20.6] - 2026-12-07

### Added
- SBOM of the whole stack: every GitHub release also carries the SBOMs (CycloneDX and SPDX) of the other images in `docker-compose.yml` - the database and the login proxy - and a list of the digests they were made from. Both are named by tag there, so an installation that pulled at another time may run another build of the same tag.

### Changed
- uvicorn 0.56.0.

## [v4.20.5] - 2026-12-07

### Security
- The image takes Debian's pending security updates when it is built (`apt-get upgrade`): the base image is pinned by digest and is not rebuilt for each of them. Today that is OpenSSL 3.5.10 (was 3.5.9), libzstd and passwd.

## [v4.20.4] - 2026-12-07

### Fixed
- An audit entry that could not be written was lost without a trace (renaming or deleting a cluster, changing or deleting a PBS connection, a recorded restore test, bootstrap, renewed enrollment, the report's first month): the action still goes through, and the failure is now logged as a warning with its reason. The same for a block of `/metrics` that cannot be built and a notification that cannot be written to its log.

### Changed
- Cleanup from CodeQL's hints: three unused names and a repeated import removed; six small test oddities tidied (files closed, a constant condition, a `None` result kept, an assert with a side effect).

## [v4.20.3] - 2026-12-07

### Security
- After saving a guest's restore-test settings the page went to whatever address the form field `redirect` named; it now only goes to a path of this site, else to `/restore`. (Found by CodeQL, which had not run on GitHub since July: its workflow was stuck and is running again.)
- Hardening without a known way in: a language is only loaded if it is one of the supported ones (its name becomes a file name), and the cluster pages log and redirect with the stored slug instead of the one from the address.

## [v4.20.2] - 2026-12-07

### Fixed
- The CI run on GitHub failed with every release: it runs all tests one after the other on one database, and a migration test dropped three tables and re-ran only the migrations it knew by number, so the tests after it worked on tables without their newer columns. The test now re-runs every migration that adds to those tables. (The sharded run of GitLab and of the release script never took that order.)

### Changed
- Everything on current versions: the image's Python 3.14 base and the helper template's Alpine (3.20 -> 3.25) by new digests; FastAPI 0.165.2, uvicorn 0.55.0, pydantic 2.14.4, psycopg 3.3.9, psycopg-pool 3.3.3, cryptography 51.0.1; ruff 0.17.6; the GitHub actions (checkout 7, setup-python 7, CodeQL 4, action-gh-release 3). CI lints and tests on Python 3.14, the version of the image (was 3.12); the code targets 3.14. Python 3.15 is not taken yet: one pinned package (resvg-py) has no wheel for it.

### Added
- SBOM: every GitHub release carries the SBOM of the image built from its tag, as CycloneDX and SPDX JSON (OS packages and every Python package as installed, the indirect ones included). GitLab's pipeline writes the Python side as a CycloneDX dependency report (job `sbom`).

## [v4.20.1] - 2026-12-07

### Fixed
- Snapshots were left without a comment (the guest's name) once a cluster's hand-back was closed ("No way back"): the remembered PVE jobs are discarded then, and Sentinel's own backup run took its `notes-template` only from such a job; the emergency jobs even had theirs removed. A run now always carries one - the taken-over job's, else `{{guestname}}` - and the emergency jobs keep `{{guestname}}` (an existing one without it gets it with the next push).

### Added
- A finished snapshot without a comment in a guest's backup target or offsite copy gets the guest's name written into its notes: on datastores in active operation only, never under a stop, a pause or a PBS's maintenance, newest first, at most 20 per datastore and cycle. The live notes are read right before each write; an existing comment is never replaced.

## [v4.20.0] - 2026-12-06

### Added
- The cluster's settings warn when a storage used for fleecing preallocates its images (a file-based storage whose `preallocation` is not `off`): creating the fleecing image of a disk of several TiB on a NAS outlasts PVE's storage lock and the backup aborts ("'storage-<id>'-locked command timed out"). One click sets `preallocation=off` on that PVE storage - one parameter, with the digest of the read before it, after the rights check, audited. The value is read from the storage list with every PVE sync (migration 49).

## [v4.19.9] - 2026-12-06

### Changed
- A running backup is guessed again while it runs, from the best there is: once its log gives a pace, the end extrapolated from it; before that (a large guest logs its first percent after a long while) what its log says there is to back up over the pace of the guest's earlier backups (median of the latest ten, else the cluster's). The duration of the last run only counts until the log names a size.

## [v4.19.8] - 2026-12-06

### Fixed
- v4.19.7 gave the measured end only to a running backup drawn on its node's lane. Sentinel's own running backup is drawn on its datastore's lane and kept the old guess ("takes longer than estimated"); it takes the measured end now too.

## [v4.19.7] - 2026-12-06

### Fixed
- The Run tab's bar of a running backup showed the end guessed from the guest's earlier runs while the guest's tile showed the end measured from the backup's log (a full read can take many times longer). The bar takes the measured end now ("expected to finish around …").

## [v4.19.6] - 2026-12-06

### Fixed
- The Run tab's expected end of a running pull ran straight through the hours its route's window is closed: the timeline's task rows did not carry the pull's route, so no window was known there. They carry the route and the source namespace now (the latter finds the disks of a pull from a namespace).

## [v4.19.5] - 2026-12-06

### Fixed
- A running pull or verify fell back to the guess stored when it started ("takes longer than estimated", a flat hour for tasks started before v4.19.0): every tick forgets its last plan while it observes, and a page drawn meanwhile had no state to guess from. The state of the latest finished observation is kept now. For the same reason another cluster's activity and bare group ids could show up at a PBS symbol for a moment.
- One running task that could not be guessed no longer takes the guesses of the others with it.
- Right after a start, before the first tick, a running pull shows no end instead of a stored one that knows no transfer windows.

### Changed
- A running pull is extrapolated from its log as soon as one disk is really fetched, in a resumed pull too: every open disk by its size at the pace of the fetched ones (what they fetched over their rate), the disk pulled now less the time spent on it, counted in the route's open windows. Disks that were there already (a resumed pull passes them in no time) do not count for the pace.

## [v4.19.4] - 2026-12-06

### Fixed
- The Run tab's bar of a running garbage collection said "takes longer than estimated" while the PBS symbol showed the end extrapolated from its log: with a PBS registered for several clusters the wrong registration was asked. Every registration is asked now.

### Changed
- What a task's log measures now always replaces an estimate made earlier. A garbage collection that is still marking gets its end from the marking's pace plus the rest guessed (the last run's sweep, else what the last run took beyond the marking, else nothing) - until now it had no extrapolated end without an earlier run's sweep, and none once a long marking's log no longer showed where the phase began. A running verify whose log reports a share gets its end from that share in the Run tab too.

## [v4.19.3] - 2026-12-06

### Fixed
- A running pull's expected end counted straight on through the hours its route's window is closed. What is left of a pull is now counted only while a window is open: an end past the window's close lands in a later window.

### Changed
- A running pull's expected end takes in what is done already: the time of every earlier run of it that was aborted at a window end (PBS keeps the chunks), and the disks its log says it is through with, by their sizes. Once a disk is through, a first pull is extrapolated at its own pace ("expected to finish around … (extrapolated)").
- A pull of a group pulled before is counted the same way from its last pull's duration.

## [v4.19.2] - 2026-12-06

### Fixed
- Running verifies and first pulls kept the end guessed when they started (a flat hour before v4.19.0, so "takes longer than estimated"), and a verify that was not Sentinel's had none. Every running verify and first pull is now guessed again by size on each look, with the line's share as it is now: when a pull beside it ends, the others' ends move up.

## [v4.19.1] - 2026-12-06

### Changed
- The timeline in the Run tab no longer shows a horizontal scrollbar (some systems drew a grey bar under it). It is moved as before: by dragging, with the wheel and the range buttons.

## [v4.19.0] - 2026-12-06

### Added
- Estimates by size. A verify is guessed from what it reads (the largest open snapshot in full, 5 % of each further one) times the datastore's pace, learned from Sentinel's own finished verifies there. A group's first sync is guessed from the newest source snapshot's size over its share of the line; later syncs keep the duration of the last pull. Until now both were the last run's duration or a flat hour.
- *Line (Mbit/s)* behind a PBS's gear (up and down alike, empty = 600). Pulls running at a PBS at once share its line. The field limits no speed.
- A running verify whose log gives no pace yet shows "≈ done 14:30" in its tooltip in place of "no progress reported yet".

### Changed
- Guessed ends are marked "≈" ("≈ until 22:00") in the Run tab.
- The estimates steer the plan as before, now with the new values: a verify waits for a backup of its group that would be due before it ends, and a first pull that does not fit the rest of its window waits for the next one.

## [v4.18.5] - 2026-12-06

### Fixed
- The start page showed a verify at every cluster whose PBS symbol or diagram holds the datastore, not only at the cluster whose namespace is read: the page asked for the PBS activity without the cluster (the key was `<pbs>@`), so nothing was left out. It now asks per cluster.
- A cluster with no place of its own on a datastore (its PBS, another cluster's offsite copies) no longer shows a group's verify in a namespace another cluster uses; it is shown at that cluster. Garbage collections and verifies of the whole datastore are shown as before.
- The Run tab's table still listed another cluster's pulls into its namespace of a shared offsite datastore (v4.18.4 left out prunes and verifies only).
- "1 verify running" on the start page and in the Run tab no longer counts Sentinel's verify of a group in another cluster's namespace.

## [v4.18.4] - 2026-12-06

### Fixed
- The Run tab's table still listed the real prune and verify tasks of ANOTHER cluster's namespace on a shared datastore (v4.18.3 only left out the decisions). A task on a group in a namespace only another cluster writes or copies into is no longer a row of this cluster's table; garbage collections, backups and syncs are unchanged.

## [v4.18.3] - 2026-12-06

### Fixed
- The Run tab listed a datastore's prunes and verifies of ANOTHER cluster's namespace on a shared datastore as if they were this cluster's. A decision about a group in a namespace only another cluster writes or copies into is no longer listed; a garbage collection still is (it concerns the whole datastore).

### Changed
- After *No way back* the open points of the active operation (a guest PVE refused, a held target) are shown as *Open points* in the *Run* tab, which then carries the mark; the tab *Emergency jobs* holds nothing but the jobs.
- Tests: the page test of *PVE prunes by itself* no longer counts the running-backup refresh a page load starts in the background (it failed a pipeline by timing).

## [v4.18.2] - 2026-12-06

### Changed
- After *No way back* the tab *Operation* is called *Emergency jobs* and is just that: the list is no longer folded, and the box *Active operation* appears only while it has an open point.

## [v4.18.1] - 2026-12-06

### Changed
- **No way back** discards the remembered PVE backup jobs (in PVE they stay switched off). The emergency backup jobs are Sentinel's own from then on: a new one takes nothing from a former job, and the next run removes from the existing ones what they once took over (`notes-template`, `performance`).
- Shorter texts: an open point in the box *Emergency jobs* is one line (`PBS | datastore | namespace`) with its explanation behind the (?); the confirmation of *No way back* is three short lines.

## [v4.18.0] - 2026-12-06

### Changed
- **Retention on an active datastore: empty fields mean the default.** A namespace without retention values of its own is now pruned by the default of the chain (PBS, app, built-in) on an active datastore too, exactly as the form says ("all fields empty = default, shown in grey"). Before, such a namespace was not pruned at all and the checklist listed it as missing. **After the update Sentinel prunes these namespaces at once by the defaults shown in grey** - set own values or tick "do not prune" first where the default is too strict. The emergency prune jobs follow (a job is created for such a namespace), and the comparison in *PVE prunes by itself* counts Sentinel's default there.
- The readiness check "retention per namespace (active datastores)" is gone with the rule.
- The marker on the selected tab of the cluster page is no longer yellow: it takes the tab's own colours inverted (text colour as ground). On the other tabs it stays as it was.
- The "!" at the *Operation* tab no longer appears for a note of the checklist (for example a namespace that gets no emergency prune job on purpose), only for a check that is not met.

### Added
- **No way back** (cluster page, tab *Operation*, admins, with a confirmation): settles that Sentinel conducts the cluster for good. *Hand back* is gone for this cluster, and the tab shows only *Active operation*, the *Emergency jobs* (folded) and *PVE prunes by itself* while PVE still prunes - no takeover checklist, no restoring of PVE's former retention. The tab is marked only for an emergency prune job that is missing or no longer pushed in one of the cluster's own namespaces, for *PVE prunes by itself* and for open points of the active operation. Nothing is written to PVE or a PBS; the remembered jobs stay stored (the emergency backup jobs take their options from them). Migration 46 (`conductor_cluster.no_return_at`, `no_return_by`).

## [v4.17.0] - 2026-12-06

### Changed
- Running verifies at a PBS symbol and a datastore ring: a cluster shows only the verifies of its own namespaces on a datastore it shares with other clusters (overview and cluster page). A garbage collection is still shown by every cluster of the datastore.

### Fixed
- The tooltip of a running verify names the guest of a snapshot in a namespace: PBS writes the namespace as `ns/<name>` in the task, which was taken for part of its name, so the guest was not found. The snapshot's time is shown as date and time instead of PBS's hex digits.

## [v4.16.1] - 2026-12-06

### Fixed
- Two routes from two datastores of one remote into one target datastore: a running pull is counted at the source datastore it reads, no longer at the first route's. Until now the planner did not see the pull beside a verify on a slow source, planned a second one every minute and the start check refused it - one line per minute in the Run tab.

## [v4.16.0] - 2026-12-06

### Changed
- Slow datastores: beside a running verify exactly one pull runs (into the datastore or out of it), and a verify starts beside one running pull. Until now a verify held every pull back, and the verify of a large group runs for days; several pulls beside a verify are still not started, and a group is never pulled into while it is verified.
- An interrupted pull holds back only the verify of its own group on a slow destination, no longer every verify of the datastore.

### Fixed
- Guest list, volumes of a running offsite sync: a snapshot PBS takes up again after an aborted pull (`re-sync snapshot`) is read from its start, so the volumes still to come are listed as pending instead of only the one running. PBS names no volume it already holds complete; those stay pending until the group is done.

## [v4.15.2] - 2026-12-06

### Fixed
- Offsite pulls: the unfinished snapshot an aborted or failed pull leaves behind no longer counts as "already offsite". Until now the pull was not resumed before a newer source snapshot was verified, the Run tab did not list it as waiting, it was not reported as overdue, and on a slow destination the verifies waited for a pull that never started.

## [v4.15.1] - 2026-12-05

### Fixed
- Running pull: a disk being pulled since another day says so with its date, not the time alone.

## [v4.15.0] - 2026-12-05

### Added
- Running pull in the Run tab: the bar's tooltip names the disk being pulled and since when, and each disk that is through with its size and rate, read from the pull's task log while a page is open. PBS logs nothing within a disk, so there is no percentage.

## [v4.14.2] - 2026-12-05

### Changed
- Backup history of a guest: a bar is a day. The four charts always span the last 30 backup days, today's last; a day without a backup keeps its place and stays empty (its tooltip says so) instead of the bars moving together.

## [v4.14.1] - 2026-12-05

### Changed
- Backup history of a guest: each of the four charts sits in a tile of its own (border and a light background), so they no longer run into each other.

## [v4.14.0] - 2026-12-05

### Added
- Running garbage collection: its expected end is extrapolated from the times in its task log. While sweeping (phase 2) from that phase's pace; while marking (phase 1) from the pace so far plus the time the last run's sweep took. The tooltip at the PBS symbol and the datastore ring names it, and so does the bar of the running garbage collection in the Run tab, which now also shows phase and percentage and draws its dotted rest to that end.

### Changed
- Garbage collection tooltip: while sweeping, the percentage alone (no chunk count).

## [v4.13.0] - 2026-12-05

### Added
- Concurrent pulls per link: beside the limit per PBS, a PBS (and the app default) can limit how many pulls run at once from one source PBS into it. Several sources then share the target's places instead of the first one taking them all. Built-in 8 = no limit of its own; the limit only holds back starts and aborts nothing.

## [v4.12.19] - 2026-12-05

### Changed
- Emergency jobs of an active cluster: an emergency prune job is listed only for a namespace the cluster backs up to or copies into. The prune jobs a shared PBS holds for other clusters are no longer shown.

## [v4.12.18] - 2026-12-05

### Fixed
- Emergency jobs of an active cluster: the list showed only the emergency prune jobs. Sentinel's emergency backup jobs in PVE and the emergency sync jobs of the cluster's offsite routes were missing, because the job inventory leaves Sentinel's own PVE jobs and sync jobs out on purpose. They are now listed from Sentinel's own records (the backup job's schedule is the text last seen on the job, empty until the first tick after a start).

## [v4.12.17] - 2026-12-05

### Changed
- Cluster page: a new last tab *Operation* holds the box *Active operation* (switch to active, hand back) - it is no longer in the Run tab. While a cluster is active the page has five tabs: the readiness checklist, *PVE prunes by itself* and the guests no longer in PVE move into *Operation* as well, and the tab gets a "!" for open points of the box, for PVE pruning by itself and (admins, checked once in the background) for a readiness check that is not met. Before a takeover and after a hand-back, *Readiness* and *Jobs* are tabs of their own as before.
- Run tab: pause and stop are one slim row - the global switch and, while the cluster is active, its own side by side.
- An active cluster lists only Sentinel's emergency jobs (box *Emergency jobs* in *Operation*); its former, switched-off jobs and their collisions are not shown.
- Job list: store and namespace are written with a bar ("store | namespace").

### Fixed
- Run tab: the count beside folded ticks ("×12") shows the tick's tooltip.

## [v4.12.16] - 2026-12-05

### Changed
- Run tab: a note about pulls names the source with its PBS ("pbs | store → pbs | store | namespace"). The pulls of another cluster into a datastore both use (their source is not in this diagram) stand after the cluster's own and are muted.

## [v4.12.15] - 2026-12-05

### Changed
- Run tab: the ticks (prune, protect) are a little thicker and show their tooltip within a few pixels around them; they were hard to hit with the pointer.

## [v4.12.14] - 2026-12-05

### Fixed
- Run tab: a bar drawn without a fill (another cluster's task, a task not started by Sentinel, the estimate of a running task) shows its tooltip on its whole area, not only on its outline.

## [v4.12.13] - 2026-12-05

### Fixed
- Conductor: a backup task whose PBS id names no namespace is no longer placed in a namespace a pull writes into. A pulled copy carries the original's time and outlives it once the source prunes; alone, it passed for the place the backup wrote to. Beside its copy in the same datastore, the original is now found (before: two candidates, none taken).

### Changed
- Overview: Sentinel's open own tasks, the PBS connections and the diagrams are read once per page for the cluster lines and the replication badge (before: twice), the latter two only when a task is open.

## [v4.12.12] - 2026-12-05

### Changed
- Delivery: stylesheets, scripts and JSON leave the app compressed (a proxy in front often compresses HTML only), and a static file linked with the deploy's cache-buster is kept by the browser for good instead of being asked for again on every page. The translations are a script of their own (`/i18n/<lang>.js`, kept for good as well) instead of about 170 kB inside every page.
- Tests: the suite runs in eight fixed shards, each with a database of its own (`scripts/run_tests_parallel.py`, the split in `tests/shard_weights.json`); a release commit on main gets one pipeline (the tag's), not two.

### Fixed
- Conductor: where two namespaces of one datastore back up the same vmid, a backup whose PBS task names no namespace is paired with the task started nearest to it, not with the first one listed (a vzdump with its PBS writer, an own backup with its history row); a PBS writer without a namespace stands for an unsettled own backup only if it started with it or later.
- Conductor: finding the namespace of a backup task no longer scans every snapshot of the group for every task of the history.
- Run tab: a running task that is not Sentinel's keeps its dashed outline without a fill (since v4.12.11 it was drawn filled while running).

## [v4.12.11] - 2026-12-05

### Changed
- Run tab: a task that is running right now is drawn in its kind's colour under a hatch that moves (backup, sync, verify, GC, restore test), instead of a slightly paler fill. A task of another cluster on a datastore both use is drawn as an outline without a fill (its guest belongs to another cluster, or the pull comes from a datastore outside this diagram); while it runs, the hatch moves inside the outline. The legend names both only when drawn. The hatch stands still under prefers-reduced-motion.

## [v4.12.10] - 2026-12-05

### Changed
- Places are written with a bar between PBS, datastore and namespace ("pbs | store | namespace") instead of a slash, everywhere: Run tab (lanes, notes, tooltips, table), guest settings, retention grids, takeover checklists, readiness checks, the offsite marker of the guest list and the activity tooltip of a PBS. A slash now only stands inside a group (vm/100).

## [v4.12.9] - 2026-12-05

### Fixed
- Cluster page: the guest list did not mark guests being copied offsite until a reload. After a spell without polls the first answer said "nothing runs" instead of "being read", and the poll left Sentinel's own pulls out of "a sync runs", so the page came back only two minutes later. The first poll now asks to be polled again within seconds, and the page keeps its 30-second pace while an own pull runs.

## [v4.12.8] - 2026-12-04

### Changed
- Overview: the replication badge of a cluster counts Sentinel's running pulls (its tooltip names each: guest, source, offsite place), not the routes with a running sync - a route runs several pulls at once. Where Sentinel pulls nothing, it counts the running sync jobs as before.

## [v4.12.7] - 2026-12-04

### Fixed
- Run tab: the line of a route's owed pulls ("20 pulls …: 2 running, 18 wait") dropped a running pull as soon as the listing showed its unfinished copy, so fewer ran on the page than on the PBS. A pull counts as running until it ends.
- Overview and Run tab: "N syncs running" counted every own pull into a datastore of the cluster's diagram, also another cluster's pulls into a shared offsite datastore. A pull now counts only for the cluster whose diagram holds its source datastore too.
- Wording: "2 running" in German was singular; the setting is now called "Concurrent pulls per PBS (in, and out)", which is how it has always counted.

## [v4.12.6] - 2026-12-04

### Fixed
- Conductor: a backup straight into a namespace was not recognised in the PBS task list and history, because PBS writes no namespace into a backup task's id. A running backup held two slots on its datastore, a finished one ended at its start, and in a namespace no sync writes into, the unfinished snapshot a failed backup left behind counted as a backup. A backup task without a namespace now belongs to the running PVE backup of the group on that datastore, else to the one namespace that lists a snapshot of the group at the task's start; with several it stays unassigned.

## [v4.12.5] - 2026-12-04

### Fixed
- Run tab: Sentinel's own backup into a namespace was drawn twice, once as Sentinel's (with the guest's name) and once as an unnamed backup. PBS writes no namespace into a backup task's id, so the task history's row was not recognised as the same backup. It is now drawn once.

## [v4.12.4] - 2026-12-04

### Changed
- A backup group is never shown without its guest's name where the name is known, written "NAME vm/100": the tooltips of running verifies (diagram and overview), a PBS's maintenance light, the readiness lists (offsite owner, ambiguous offsite group), an offsite route's checklist (owners, coverage, newly pulled groups), the bar tooltips of the Run tab and the conductor's notifications. A bare vmid gets the name too ("NAME (100)"): the box *Active operation*, the refusals of a takeover and the outdated copies in the diagram. The name comes from the group's place (PBS, datastore, namespace) in the last observation, never from the vmid alone; a notification's repeat key does not contain it.

### Fixed
- Tests: the attention test no longer depends on the time of day (it failed in the first minutes after the nightly start time) and no longer leaves own tasks behind.

## [v4.12.3] - 2026-12-04

### Fixed
- Run tab notes: a group's guest is named only by its own namespace. v4.12.0 could take the name from a task of the same vmid in another namespace of the datastore, which is another cluster's guest.

## [v4.12.2] - 2026-12-04

### Changed
- Run tab: the notes about waiting verifies carry no (?) any more; the line says why they wait.

## [v4.12.1] - 2026-12-04

### Fixed
- **Run tab notes name every guest they can.** v4.12.0 named a group's guest only when a task of it stood in the shown period; the name now comes from the namespace the group lies in (whose cluster writes or copies into it), as for the timeline's bars.
- **Pull notes are short and name the destination whole**, with its PBS: *21 pulls a → pbs / b / ns: wait*; the reasons in words are in the hover.

## [v4.12.0] - 2026-12-04

### Changed
- **Run tab: short notes.** Verifies that wait for a write of their group take one line per reason with the count (*9 verifies wait for the offsite pull.*) instead of one sentence per group; the groups per datastore are in its hover, the explanation behind its (?). A route's pull note no longer says the total twice (*Pulls a → b: 21 wait for a free pull slot.*).
- **Run tab notes name the guest** beside its group (*NAME vm/102*) wherever the box knows it, instead of the bare group.
- **Run table: the time is from – to** once a task has ended (the end with its date only on another day); a running task and an instant one (a prune) show their start.

## [v4.11.0] - 2026-12-04

### Changed
- **Run table: the status symbol stands in front** (first column); the words of a row that has some (why not started, why failed) stand at its end, on one line, whole in their hover.
- **Run table: pages instead of a scroll box.** 20 rows on a page, *Back* / *Next* turn them; the page is kept while the box refreshes.
- A failed task says *failed – …* instead of *attempted: failed – …*.

## [v4.10.0] - 2026-12-04

### Changed
- **The Run box has one table.** *Latest decisions* and the folded *Scheduled jobs of the last 24 hours* are one list, newest first: what Sentinel decided and the real tasks no decision stands for. Columns *Time*, *Action*, *Place*, *Status*; the reason column is gone.
  - The status is a symbol. Words stand beside it only where they say something (why not started, why failed), on one line; the whole text is in the hover and in the log. A finished row has no hover.
  - An abort has no row of its own: the aborted task keeps its kind's symbol and carries the abort symbol, its hover says *Abort sent* and why (*End of the sync window*). An abort that was not Sentinel's just says *aborted*.
  - No cell wraps: time, action and place are as wide as their longest entry; the table scrolls inside its own height (at most 100 rows, rows that need a look are never left out).
- The tooltip of an aborted bar no longer repeats the raw task text under the sentence that says why.

## [v4.9.0] - 2026-12-04

### Changed
- **An offsite pull aborted at the window end is resumed first, and its progress is kept.** PBS keeps the chunks a pull fetched and the next pull skips them, so a group too large for one window gets through over several nights. Three things stood in the way:
  - Such a group started last in every window (no estimate: it never finished). Now a pull that was aborted at the window end goes first in the next window (the one waiting longest first) and takes the whole window.
  - A garbage collection on the destination could delete the fetched chunks. While such a pull waits, the destination's GC waits, at most 14 days from the first abort; the Run tab says so (*GC waits: the interrupted sync of … is resumed first (at most until …)*), and no *GC overdue* alarm is raised for it.
  - On a slow destination a verify that would still run when the route's next window opens is not started while such a pull waits (within the same 14 days; a running verify is never aborted). The Run tab says so too.
- **Run tab tables.** The table of the last 24 hours has the same symbols for kind and status as *Latest decisions*. *Latest decisions* names the guests like that table does (also another cluster's guest on a shared datastore). Every row stands on its own: prunes are no longer folded into "5 prunes carried out". The reason column stays empty where the reason is only "the backup is due".
- Places read *PBS / datastore / namespace* with blanks around the slashes, in the Run tab, the guests' plan column and tooltips, the offsite and takeover boxes and the readiness list.
- *aborted by Sentinel: …* is now *aborted: …*.

## [v4.8.4] - 2026-12-04

### Fixed
- **Latest decisions: "carried out – result not recorded" for tasks that had ended fine.** A decision is listed by its estimated end, its task was read by its real times. A task that ended earlier than estimated (a verify estimated at an hour, done in ten minutes) left the 24-hour window while its decision was still shown, and the row lost its result. The table now reads the tasks of the decisions it shows by id.

## [v4.8.3] - 2026-12-04

### Changed
- **Latest decisions: symbols instead of words.** The kind of a row (backup, sync, verify, GC, prune, …) is a symbol in the kind's colour, and the status is a symbol: a tick for *carried out: done*, a triangle for *running*, a dashed circle for *would start*. Rows that need words keep them beside their symbol (failed with its reason, aborted, not started, unknown, folded lines). The word is the symbol's tooltip and stays readable for screen readers.
- Timeline tooltips: quieter than in v4.8.2. The tooltip has a border in the bar's colour and its first line is the headline in that colour, no longer a filled band.

## [v4.8.2] - 2026-12-04

### Changed
- **Timeline: the first line of a bar's tooltip is a headline.** It is bold and sits on a band in the colour of the bar (backup, sync, verify, GC; red for a failed run), so what the bar is reads at a glance. Other tooltips are unchanged.

## [v4.8.1] - 2026-12-04

### Changed
- **Run tab: less text, one way to pause.** The cluster's own switch in *Active operation* now has *Pause …* and *Stop …* that open a dialog, exactly like the status line for all clusters (duration 30 minutes to 4 hours or an own number of minutes; the stop dialog lists what it does). Until now it had a minutes list beside the button and a browser confirmation.
- The describing sentence of *Active operation* and the date since when the cluster is active moved into a **?** beside *Active*; *Hand back …* got a **?** that says what it does.
- *Activity* / *Dry run*: the explanation of the bars moved into a **?** in the box heading. The headline is short (*1 verify is running right now.* instead of *Sentinel is running right now: 1 verify run.*), and *Conducting since …* is gone.

### Fixed
- Tests: the local TLS server of the certificate tests no longer prints a traceback when the client refuses a changed certificate (which is what those tests check). The CI log looked like a failure although every test passed.

## [v4.8.0] - 2026-12-03

### Changed
- **Verify: a group's new snapshots every five days in one task, planned anew every day, never aborted for a backup.** Until now every group was verified after every backup. PBS reads a chunk once per task, so that read nearly the same data every day, and on a slow datastore a verify of a large group that needs more than a day's free hours was aborted every evening when the backups started, without ever finishing. Now:
  - A group with new snapshots gets its verify when its last verified snapshot is *Verify new snapshots every … days* old: a new setting, default 5 (1 to 90), in *Settings → Run → Maintenance*, per PBS and per datastore (migration 44). It holds for every datastore, fast or slow; the groups spread over the days by themselves. A group without any verified snapshot, a failed verify and the re-check are due at once, as before.
  - Each day is planned on its own: no new verify on a datastore while the night's backups still flow there; after them the due group with the longest expected verify starts first, then the others only while they are expected to end before the next night's backups start.
  - Sentinel no longer aborts its verify when a backup starts on a slow datastore. A verify that takes longer than expected runs on beside the backups, over two days if need be.
  - While a verify runs on a slow datastore, one backup writes there at a time instead of two.
  - To know: a pull copies only verified snapshots, so an offsite copy can be up to five days older than the newest backup.

## [v4.7.6] - 2026-12-03

### Changed
- **Run tab: the offsite note names only pulls that are still owed.** The note counted every group whose offsite copy is older than its newest snapshot, including those *already pulled in this weekly cycle* – with daily backups and weekly pulls that is every group, every day, so the note read as if copies were missing while everything was as planned. A group pulled in this cycle is no longer counted; a route with nothing owed says nothing. The line is shorter: the datastores without the PBS names, short reasons (*Offsite store-a → store-c/site: 4 pulls are owed – 3 wait, datastore busy; 1 start next.*).

## [v4.7.5] - 2026-12-03

### Fixed
- **No *backup missed* alarm for a guest a settings change makes due in the day.** The check ran every minute after the night's end and asked only whether a guest was due now: switching a weekly guest to daily in the afternoon (even for a minute) sent *The backup of … was still due when the night ended*, although it was not due then. A night is now judged once, in the first cycle after its end; what a change of cadence, target or the backup switch makes due later is no miss of that night. The same holds for *hourly_missed* and the daytime window (migration 43, two columns on `conductor_cluster`).

## [v4.7.4] - 2026-12-03

### Fixed
- **Offsite: no verify of a copy an aborted pull left unfinished.** A pull Sentinel aborts at the end of the sync window can leave a snapshot directory without a manifest at the target. PBS lists it as unfinished, and with no backup running Sentinel took it for a snapshot that had finished since the last listing: the group's verify started and failed at once (*manifest load error*). In a namespace a pull writes into, a snapshot listed unfinished is now never a copy until a listing shows it finished: it gets no verify and no protection and does not count as the current copy, so the next pull fetches it.

## [v4.7.3] - 2026-12-03

### Added
- **Run tab: why offsite copies are not being pulled.** For every active route of a datastore the diagram shows that has copies missing (a guest's newest verified and encrypted snapshot is not offsite), a note says how many and why, by reason: being pulled now, already pulled in this weekly cycle, no verified and encrypted snapshot yet, waiting for the next window, held (pause, stop, maintenance), backing off after a failure, a sync running into the namespace, a slow datastore busy, no free pull slot, no longer fitting this window, or starting next. From the last cycle's plan; no call to a PBS.

### Fixed
- **Offsite: a sync run whose source is not known no longer marks a whole shared namespace as pulled.** v4.7.2 attributes a foreign sync job's run to its own source datastore by the job's id. Runs stored before job ids were recorded (and runs of a job that is gone) carry none and still counted for every group in the namespace, so the groups of a second route into that namespace kept waiting for the next weekly cycle. Such a run now does not count in a namespace fed from several datastores (with one source it counts as before). Not counting costs at most one pull that finds something new: a group whose copy is current is never pulled.

## [v4.7.2] - 2026-12-01

### Fixed
- **Offsite: a run of another route's sync job no longer counts for this route's groups.** Two routes may copy into one namespace from different datastores. The last successful run of a sync job that Sentinel did not start counted for every group in the target namespace, whatever datastore the job pulled from: one route's run marked the other route's groups as *pulled this cycle*, and they waited for the next weekly cycle although their own job had failed or was aborted. A job's run now counts only for the groups whose guest backs up into the datastore that job pulls from (by the job's id; a job whose source is unknown counts as before). The same holds for the back-off after a failed run.

## [v4.7.1] - 2026-12-01

### Fixed
- **A guest's own retention no longer shows the default's numbers in grey next to it.** A guest's own retention replaces the default whole (as it always did); the form still showed the inherited values in the empty fields, which read as if they applied too. Now the greys show only while all fields are empty, vanish as soon as one field is filled (also while typing, in the namespace and PBS grids too) and come back when all are emptied. The hint says so: *All fields empty = the default (shown in grey). Once one field is filled, only what is entered applies; empty fields then keep nothing.*
- **A guest whose target namespace is set to *do not prune* says so.** Its retention fields showed no grey values and no reason. The box now says that Sentinel removes nothing there, that there is no default and that a retention entered here has no effect while that stays (follows the chosen target live).

## [v4.7.0] - 2026-12-01

### Added
- **Run timeline: an estimate for running tasks.** After a task Sentinel started that is still running, the timeline draws a dashed outline in the kind's colour from *now* to its estimated end; the tooltip adds *probably until {end} (estimate)*, or *takes longer than estimated (estimate: until {end})* once that moment passed (then nothing is drawn). The end is the one the executor wrote into the task's decision row when it started it (decided at + the last run's duration, found by the UPID). Legend entry only when drawn. Tasks that are not Sentinel's have no estimate.
- **Run timeline: guest names of other clusters on a shared datastore.** A verify, GC, prune, sync or backup on a datastore of this cluster's diagram that belongs to another cluster's guest now carries that guest's name and the cluster (*Verify: name (vm/101) · cluster*; the jobs table shows the name too). Evidence: the task's own cluster for an own backup or pull, else the namespace when exactly one cluster writes or copies into it - never the bare vmid. Such a task still does not count as this cluster's.

### Fixed
- **Tests: two tests of the Run tab's night line no longer depend on the time of day** (they failed between the end of the night window and its next start).

## [v4.6.0] - 2026-12-01

### Added
- **One wrench per maintenance window after the cluster's name** (start page card and cluster page header). A planned window - one-time or weekly - shows a grey wrench whose tooltip names time, duration and reason (*Maintenance planned: Thu 03.12.2026 21:00 · 2 h – firmware*, *Maintenance weekly Tue 22:00 · 3 h – … (next: …)*); the window that holds is drawn in the shield's colour and moves (no motion with `prefers-reduced-motion`). For admins a click opens that window's edit form on the *Maintenance* tab (`#mw-{id}`; tabs.js opens a folded form the hash points at). A past one-time window has none. The wrench moved from before the name to after it.

### Changed
- **A verify waits for a write of its group that is about to come.** A verify of a group no longer starts when a write of that group is pending or would start before the verify ends - the guest's own backup on a backup namespace, the route's pull on an offsite namespace (a source snapshot not pulled yet, or the source's backup of tonight). One verify afterwards takes the old and the new snapshot instead of two verifies reading nearly the same chunks (seen: a 4 h 43 min verify at 17:24, the backup at 18:36 inside it, a second 4 h verify right after; PBS remembers read chunks only within one task). Expected run: the group's last successful verify (1 h without one) plus 30 min, at most 8 h. No wait for hourly guests, guests gone/excluded/needing attention, nodes offline or in maintenance, a backup or pull in back-off, clusters or routes not conducted, paused, stopped or in a maintenance window; a pending write holds at most until the night window ends and 12 h after the backup day started (a pull: 12 h after the source snapshot ended). Derived from the database every minute (survives a restart), identical in the dry run and the simulator. The Run tab says *Verify of vm/… on … waits for tonight's backup* (or *… for the offsite pull*).

### Fixed
- **Run tab: the tooltip and the jobs table of a real verify, GC, prune or sync now name its namespace.**
- **Run tab: on a datastore two clusters share, Sentinel's own verify, GC or prune of another cluster's vm/NNN no longer carries this cluster's guest name** (same evidence as for PBS tasks).

## [v4.5.0] - 2026-12-01

### Added
- **Extend a running maintenance window.** While a maintenance holds, its line offers *Extend by + 30 min / + 1 h / + 2 h* beside *End maintenance* (admins; new POST `/clusters/{slug}/conductor/maintenance-extend`). A click lengthens only the occurrence that holds (with overlapping windows: the one that ends last); clicks add up, duration plus extension at most 7 days. A weekly window has its normal duration again next week; editing a window drops its extension. The list shows *extended by …* at the running window; audited as `conductor.maintenance_extended` and listed in the report's conductor events. Migration 42 adds `extended_occurrence_start`, `extended_minutes` and `extended_by` to `conductor_maintenance`.

### Changed
- **Maintenance windows have their own tab.** The cluster page gets a tab *Maintenance* after *Run* (`#run-maintenance`, admins) with the box *Maintenance windows*; it left the *Settings* tab. While a maintenance holds, the tab carries a wrench and shows the maintenance line (extend, end) above the box - the same line as on the *Run* tab; *End maintenance* is the primary button there, and both forms return to the tab they were used in. The box's explanation moved behind a *?* at its heading.

## [v4.4.0] - 2026-11-30

### Added
- **Maintenance windows per cluster.** A planned pause of one cluster with a reason, one-time (date and time) or weekly (weekday and time), 15 minutes to 7 days, managed by admins (the same role that may pause the cluster) in a new box *Maintenance windows* on the cluster's *Settings* tab: list with next occurrence, kind, duration, reason and who; edit, delete (with confirmation) and add (presets 1/2/4/8 h or custom), validated on the server. While a window holds, Sentinel starts no backup of the cluster (hourly guests included) and no offsite pull of its guests - the same gate as the pause, in the planner (so the dry run and the simulator plan nothing into an upcoming window) and again in both executors right before a start (new held reason `cluster_maintenance`, *Maintenance until {until}: {reason}*). What runs finishes, nothing is aborted, prune/GC/verify go on, the emergency backup jobs keep being pushed. Weekly windows follow local time across DST (a start in the skipped hour moves to the next valid time, the repeated hour happens once, the duration is real time); overlapping windows count as one. The *Run* tab shows *Maintenance until {time} – {reason}* with *End maintenance* (ends only the current occurrence; a manual pause or stop stays, a stop wins in wording) and the backups of the cluster still running; the timeline draws the window as a hatched band in the time axis and behind the node lanes (legend entry only then); a wrench marks the cluster on the start page and in the cluster header. A backup that did not run because of maintenance is no alarm: no `backup_missed` for a night a window overlapped, no `hourly_missed` when every slot lay in one; the night list names the maintenance instead. Created, changed, deleted and ended windows go to the audit log (`conductor.maintenance_*`) and to the report's conductor events (without the reason). Migration 41 adds `conductor_maintenance`; past one-time windows are deleted 90 days after their end.

### Fixed
- **Run timeline: a backup on a datastore two clusters share was shown in both, with the other cluster's guest name.** A task from the PBS task history was named after the guest of this cluster with the same vmid. Now a PBS task counts as this cluster's guest only by hard evidence: its namespace is one only this cluster's PVE storages (or its routes' copies) write into, or - in a namespace another cluster writes into as well - this cluster's own PVE backup run of the group began within 2 minutes of the PBS writer. Without evidence the run is shown without a guest name. An own backup Sentinel started for another cluster on the shared datastore stays on the datastore's lane, without a name and off this cluster's node lanes.
- **Emergency prune jobs after a failed removal: the documentation said they keep being pushed.** When a datastore is no longer conducted and only the removal of its emergency prune jobs is left, a failed removal holds the datastore for 15 minutes and the push waits for the same hold, so the jobs are not pushed while the removal keeps failing and fire at most 7 days after their last push. That behaviour stays (a datastore Sentinel no longer conducts falls back to the dead-man's switch); the module docstring and the admin documentation now say so instead of claiming the jobs keep being pushed.

## [v4.3.0] - 2026-11-30

### Added
- **Why an own task failed, in the Run tab.** When a verify, garbage collection, pull or backup Sentinel started ends with an error (or with warnings that name a line), Sentinel reads its task log once (the last 2000 lines, short timeout, no retry; never failing the settle) and keeps an excerpt with the task: the lines that match an error pattern (each text once, `(0 errors)` and progress lines left out) and the last 15 lines, at most 60 lines and 8 KB, one marker where lines were left out. In *Latest decisions* and the folding list of the last 24 hours' jobs the status of a failed row names the first line that says why (*attempted: failed – verify …/drive-scsi4.img.fidx failed: chunks could not be verified* instead of PBS's *verification failed - please check the log for details*) and opens the excerpt (monospace, wrapping, scrolling in its box). An opened block, a folded row and the jobs list stay open across the minute refresh. Admins can read the last 2000 lines live with *Whole log* (new GET `/clusters/{slug}/conductor/task-log/{id}`, admins only like the other reads that ask PBS/PVE; the task must belong to the cluster, PBS/PVE and UPID come from the stored row; plain text, shown as text; a clear message when the log is gone or the PBS does not answer). Migration 40 adds `conductor_tasks.log_excerpt` and `group_snapshots` (nullable, no backfill; they go with the row).
- **Notifications of failed own tasks carry the log.** The alarms for a failed GC, verify, pull or backup add up to five error lines of the excerpt (*From the task log:*).

### Fixed
- **A failed own verify is no longer repeated while nothing changed.** After a failed verify the planner only had the back-off (1 h, doubling, at most 24 h), so a verify failing deterministically (a snapshot directory without a manifest) ran again and again. Now Sentinel keeps the group's backup times as PBS lists them right after the failed verify and starts no verify of that group until a snapshot came or went or one was verified after it; derived from the database every tick, so it survives a restart. The Run tab says so above the timeline.
- **Every failed own verify raises exactly one notification.** The *corrupt snapshot* alarm only came from the observer's fresh read of the group after the verify ended, and that read is skipped as soon as the stored snapshot listing already names the verify (PBS writes the verify state into each manifest while the task runs, so a sync during a longer verify was enough) - then no alarm came at all. A second gap: a failed verify settled while the same group still had a corrupt snapshot from an earlier verify in the observation got no alarm of its own, and the general alarm was deduplicated per group for 24 hours. Now the settle reads the group's snapshot list once: *corrupt snapshot* when PBS flags a snapshot failed by exactly this task, else *Verify failed* (renamed from *Verify ended with an error*), once per task.
## [v4.2.1] - 2026-11-30

### Changed
- **Dark theme: "failed" is red, not pink.** The dark theme's critical colour was a pastel pink (`#f4a3ad`); failed runs in the Run timeline and its tables, failure texts and critical marks looked rose. It is now a clear red (`#ff5148`, contrast about 5.5:1 on the panel); the soft critical background follows it. The light theme is unchanged.

## [v4.2.0] - 2026-11-30

### Changed
- **Run timeline: a colour of its own per task kind.** Backup, sync, verify and garbage collection bars use dedicated colours (`--kind-backup`, `--kind-sync`, `--kind-verify`, `--kind-gc`, light and dark; at least 3:1 against the panel) instead of the state colours, so backup and verify no longer look alike in the dark theme. Red stays *failed* only; prune keeps its outline, restore and other tasks their grey.
- **Run timeline: zoom and pan.** A toolbar above the chart picks the visible span (*6 h*, *24 h*, *all* = the whole 36 hours) or zooms with *−* / *+*; Ctrl/⌘ + wheel (and a trackpad pinch) zooms around the pointer, a plain wheel still scrolls the page; dragging with the mouse pans, touch scrolls natively. *6 h*, *24 h* and the first zoom-in centre on *now*. Lane names and row captions stay in view while panning. Zoom and the visible time survive the minute refresh and tab switches (the zoom level also in the browser's storage); a bar focused with the keyboard is scrolled into view. Only the chart scrolls, never the page.
- **Sentinel is the norm: only the exception is marked.** The timeline no longer marks Sentinel's own bars (no *S*, no *S?*; the legend entry is gone; aborted or unknown own runs stay faded) and the lane chip *active* is gone. A real task that Sentinel did **not** start where Sentinel conducts its kind (prune, GC and verify on an active datastore; backups of an active cluster's guests; syncs into a datastore whose routes are all active) is drawn with a dashed outline in its kind's colour and no fill, its tooltip opens with *Not started by Sentinel*, the jobs list marks it *foreign*, and the legend explains it only when such a bar is shown; *filled: scheduled jobs* is shown only where lanes are not conducted. A lane chip *dry run* marks a datastore in dry run in a box that also shows active ones. The notes above the chart name only what is not conducted (*Prune, GC and verify on the datastores in dry run are only planned.*, *The cluster is off: its backups run through PVE's backup jobs.*). App-wide likewise: the diagram's tooltip of a route Sentinel pulls names the route only, a route Sentinel knows but does not pull says *Not pulled by Sentinel (dry run)* / *(off)*; the boxes *Active operation* of a cluster, a datastore and a route say *Active since …* and what the controls do, without restating that Sentinel runs it.

## [v4.1.0] - 2026-11-30

### Changed
- **Cluster page: the tab *Run* is split into four tabs.** *Run* now shows what is happening: the status line (*Pause …*, *Stop …*; only here), the box *Active operation* and the timeline box (*Activity*/*Dry run*); viewers and operators find the mode line here. *Settings* (admins) holds the settings box with *Retention*, the hourly window, the proposal and the conflicts. *Readiness* holds the readiness checklist (admins), *PVE prunes by itself* (admins and operators; viewers get the start page's one line) and *No longer in PVE*. *Jobs* holds *Scheduled jobs* with the collisions. A tab with nothing in it for the cluster and your role is not shown; the boxes keep the visibility they had. The tabs are in the address (`#run`, `#run-settings`, `#run-readiness`, `#run-jobs`); links to a box (`#dryrun`, `#readiness`, `#pve-prune`, `#gone-guests`, `#cluster-active`) open its tab and scroll to it, also after the readiness list has loaded above it. Saving the settings, the retention or applying the proposal returns to *Settings*; *Switch off in PVE* and its restore (also from a datastore's dialog) return to the box *PVE prunes by itself*; pause, stop, takeover and hand back return to *Run*. The dot for open decisions moved to *Settings*, the "!" for *PVE prunes by itself* to *Readiness*; the readiness list is only known live, so its tab has no marker for missing items. The dry-run box and the readiness list still load (and the dry run refreshes) only while their own tab is open. The note "Nothing to show yet" is gone with the empty tab.
- **`backup.sh`: the daily dump no longer contains the chunk index.** The rows of `pbs_group_chunks` and `pbs_snapshot_chunks` (the index behind the space per guest, since v3.29.0; about 8 MB per TB of backed-up data, digests that do not compress) are a cache Sentinel reads again from the PBS by itself. The dump now leaves these rows out and keeps the two tables, empty; it shrinks from hundreds of MB to a few MB. After a dump is played back, the space per guest fills up again over the next syncs, as on a new installation. `BACKUP_FULL=1` dumps the rows too. The dump is now the roles plus the application database with its `CREATE DATABASE` (before: `pg_dumpall` of the whole instance); it is played back with the same command.

## [v4.0.2] - 2026-11-29

### Changed
- Documentation: README, admin and user guides, ADR-0006 and the PVE API notes describe v4 as it is (cluster, datastore and route switches; no notification-mode on Sentinel's backups; pause/stop per cluster; no longer called experimental).

## [v4.0.1] - 2026-11-29

### Fixed
- The diagram no longer draws a line "never" for Sentinel's idle pull job beside the line of its route (the idle job carries no namespace yet and was not matched to the route).

## [v4.0.0] - 2026-11-29

**Backup Sentinel conducts the backups completely.** With this release every part of the conductor is in place: for clusters, datastores and offsite routes an admin switches to active, Sentinel starts each guest's backup itself (nightly, weekly, or every N hours in a daytime window), prunes, verifies and garbage-collects, pulls the offsite copies, and orders its own restore tests around all of it - each part opt-in, with a dry run, a takeover that remembers what it switches off, a hand back, and emergency jobs on PVE and PBS for the case that Sentinel disappears.

### Added
- **Cadence "every N hours" within a daytime window:** a guest of an active cluster can be backed up every N hours (1–12) from the cluster's window start (*Stündlich ab* / *Stündlich bis* in the box *Ablauf*, default 07:00–19:00), with its nightly daily backup kept (box *zusätzlich nachts sichern*, on by default) or not. The hourly run is the one exception to the night window; one backup per node and the datastore slots still apply, a guest whose run is still open is not started twice, a missed slot is not caught up (the next counts). The retention must keep hourly snapshots: the form refuses *stündlich* without keep-hourly, and the readiness row *Aufbewahrung der stündlich gesicherten Gäste* is ✗ otherwise. Offsite copies are not hourly; emergency jobs and monitoring treat these guests as daily. Dry run and timeline show the hourly runs; the takeover preview lists *täglich → stündlich* as a cadence change. Migration 33.
- **The day's hourly runs on the Run tab:** under the night line "Tagsüber: X von Y stündlichen Läufen gesichert, Z fehlgeschlagen." The night line keeps counting the night only.
- **"braucht Aufmerksamkeit" in the guest table:** a guest whose own backup failed twice in one night or whose start PVE refused carries a red mark until an admin acknowledges it (*Gesehen* in the expanded row, audited); such guests are listed under *Fehlgeschlagen* in the night line.
- **Notifications:** an hourly guest without any successful run in the whole window (once per guest and day; single missed slots are not reported), one of Sentinel's emergency backup jobs ran, an enabled PVE backup job that is not Sentinel's on an active cluster (once a day), a target datastore not reachable at night (once a night), a guest that is no longer in PVE (once), and "Inventar unvollständig?" when many guests are missing from PVE's answer at once.
- **Restore tests in the conductor's planner.** A *scheduled* restore test whose source datastore is switched to *active* starts only when the planner allows it: no garbage collection running (or just started) there, a due GC on an otherwise idle datastore first, no prune of the same group, on a *slow* datastore nothing else heavy, never during a global stop or pause or PBS maintenance. The restore queue asks the conductor as its last check before the start and can only wait: no restore is started that the queue would not have started anyway, and no manual start is added. In dry run the decision is only recorded; manually started tests are never held; with no datastore in dry run or active the queue is unchanged. Priority: backup > sync > restore test > verify > GC. A running restore test counts as heavy work on its datastore while it reads from the PBS (also between the disks of a multi-disk guest; no GC, no slow-datastore verify, no prune of its group meanwhile); the conductor never aborts one. The restore host must name the PBS as a registered connection or one of its aliases, else its tests are not gated (logged once).
- **A restore test held for 24 hours is notified** once per run (Gotify, like the other conductor alerts).
- **Why a restore test waits** is shown in the Run box (lane *Restore tests*: planned / waiting and ran; rows in *Latest decisions*: held, released, dry run, started manually despite …), in the PBS's maintenance light (a startable test counts as due, a waiting one is listed without colour) and on the restore page under the queued run.
- **Reports list what Sentinel ran itself.** The monthly NIS2 report gets an appendix *Conductor: what Sentinel ran itself* (per datastore: carried out, failed, aborted, outcome unknown, held, success in whole truncated percent; a failed attempt that later succeeded is not counted; every switch, takeover and hand-back with its date, no time of day and no failure text); each cluster's PDF gets its own part. The weekly report gets one line per datastore ("1× GC · 3× Prune · 1 failed · 2× held"). Archived reports are not rebuilt. The first report after the update counts held moments of the last 12 days only (the decision rows are kept 14 days); failures to start (no connection, re-check failed, missing permission) count as failed, not held.
- **Restore tests and Sentinel's own backups (stage 3):** on a slow datastore a scheduled test waits while a backup writes there, on a normal one it starts beside them; the night window bounds the wait. A running restore test never holds back a backup. The reports count Sentinel's own backups (a failure is cancelled only by a success of the same guest within 24 hours), count a backup waiting for its node, a slot, its last result, the night window or PVE's lock as held, and list each cluster's takeover and hand-back with the PVE backup jobs switched off/on and the emergency backup jobs created/removed, and each cluster's pause and stop; a refused takeover is not listed.
- **Restore tests and Sentinel's own pulls (stage 4):** a pull goes before a restore test; on a slow datastore a scheduled test waits while a pull reads out of it or writes into it, on a normal one it starts beside it; a running restore test never holds a pull back. A pull's `reader` task on the source PBS is no longer taken for a restore. The reports count Sentinel's own pulls, count a pull's waits as held (route switch, slot, namespace pull, busy end, back-off, stopped cluster) and its owner/slot failures as failed, and list each route's takeover and hand-back with the sync jobs whose schedule was removed or restored and the emergency sync job, and each route mode change.
- **Restore tests beside hourly backups:** an hourly backup holds a restore test on a slow datastore like any backup; a scheduled test queued for 12 hours starts beside backups and pulls anyway (never beside a verify, a GC, another restore or a prune of its group), so a slow datastore busy all day never starves it.
- Under the hood: migration 38 (the conductor's decisions per day, kept for the monthly report beyond the 14 days of the decision rows) and 39 (Sentinel's own sync jobs marked in the stored job list), additive.

### Changed
- **A suspiciously incomplete inventory is not taken for deleted guests:** when more than 3 and more than 20 % of a cluster's guests are missing in one sync, they stay normal guests (backed up, counted, covered by the emergency jobs, monitored) until the next sync confirms it.
- **The night summary counts any OK backup since the night began** (an emergency job, a PVE job, a manual run), not only Sentinel's own.
- **Slow datastores:** a guest gone from PVE never holds verifies back; after an own verify was aborted for a backup in a night, no new verify starts there for the rest of that night while a guest is still due. The silent 6 h hold after a verify PBS skipped entirely ends as soon as a new unverified snapshot is listed.
- **Readiness, the takeover preview and the proposal** leave guests gone from PVE out.
- **"Aktiver Betrieb":** the duration, *Pause* and *Stopp* stay in order on one line; at narrow widths *Pause* never ends up alone under *Stopp*. An active cluster's settings form shows *aktiv* and can be saved again.
- "1 Snapshot" / "N Snapshots" in the box *In PVE nicht mehr vorhanden*.

### Fixed
- **The cluster diagram shows one line per offsite route.** Sentinel's own sync jobs (the schedule-less pull slot job `bs-pull-…` and the emergency job `bs-esync-…`, recognised by id AND comment mark) no longer appear as extra "never run" lines under the offsite datastore. The line of a route Sentinel pulls shows the latest of the taken-over job's last run and Sentinel's own last successful pull (a failed own pull after it: ✗ with its time; an own pull running: running), and its tooltip says "Sentinel zieht diese Route". The copy window of the monitoring ignores Sentinel's own jobs.
- An own backup whose status stays unreadable is closed as lost 24 h after its start even across restarts (the timer lived in memory and restarted with every deploy, so the guest could stay out of the plan every night).

## [v3.44.0] - 2026-11-29

### Offsite — to be released as v3.44.0

**Sentinel can pull an offsite route itself, for the routes you choose.** Each offsite route gets a switch of its own (*off → Dry-Run → active*). On a route switched to *active* Sentinel pulls each guest's group onto the offsite PBS once per cycle, inside the route's windows, collision-free and restart-safe – after a checked takeover of the route's PBS sync jobs, with an emergency sync job as dead-man's switch. Opt-in per route and off by default; experimental until it has run on a pilot. This release is not "v4": v4.0 is reserved for full conduct.

#### Added
- **A route's own switch** in the datastore window (box *Sentinel pulls this route*): the form sets *Off* or *Dry-Run* only; *Switch to active …* (from Dry-Run, no minimum time) opens a checklist (offsite PBS ≥ 4.1 and all tasks readable, the token's rights including `Remote.Read` on `/remote/<remote>/<store>`, the owners of the offsite groups per group, the remote, the source datastore, the sync jobs, and whether Sentinel would copy less than today – then only with an explicit, audited confirmation); *Hand back …* restores every remembered schedule exactly and reports a job a human changed since. Audited old → new.
- **Pulls through own sync jobs without schedule** (`bs-pull-…`, one per slot): prepared right before each run for exactly one group, run as exactly the group's current owner (owners are mixed within a namespace; a group's owner is never changed), `transfer-last=1`, `remove-vanished=0`, `verified-only`/`encrypted-only` as the taken-over job. Never two pulls of one group, never beside a sync into the namespace, at most *pulls per direction*, slow datastores respected; own pulls are aborted at window end and on stop, never someone else's; a pull of unknown outcome is not repeated blindly.
- **Emergency sync job per active route** (`bs-esync-…`): fires once at the next cycle start + 2 h that lies at least 2 h ahead, pushed forward while Sentinel runs; a run and a job not pushed for 2 days are notified.
- **"Offsite läuft" and the timeline** follow Sentinel's own pulls from their first minute (solid bars with *S* on the offsite lane).
- **`pbs-bootstrap.sh --conductor-remote REMOTE/STORE …`**: `RemoteSyncOperator` on exactly `/remote/REMOTE/STORE` for the user and the token (`--revoke`, `--dry-run`).
- Notifications: an own pull failed, an offsite copy overdue, the emergency sync ran or was not pushed, a route changed by hand since the takeover.
- Under the hood: migrations 35 and 36 (route switch, route jobs, pull slots, own pulls and job ids in the task history); the read-only scan allows exactly the new writers `sync_exec`, `emergency_sync`, `route_takeover`.

#### Changed
- **Pulls beside the backups of v3.43.0:** a cluster's pause holds its guests' pulls (read again right before each write), a cluster's stop aborts Sentinel's own pulls of its guests' groups; the night window gates only backups, pulls follow their route's windows; a running pull never holds a backup (two backup writers also on a slow datastore), a backup or verify on a slow end holds a pull.
- **An own pull that ended but is not settled yet** (as v3.43.7/9 for verify, GC and backups) holds its group, so the plan made right after its end never pulls it again. Its line and ends are free at once: PBS no longer runs it and the executor reads them fresh. The executor also refuses a group Sentinel pulled OK this cycle (read after the settle: *offsite_pulled_this_cycle*). A pull that found nothing to copy ends OK and raises no alarm. A guest gone from PVE gets its last snapshot pulled once (it stays an offsite copy) and is never "copied less than today".
- Texts that said Sentinel starts no syncs yet now name the route's switch (the *Run* box, the timeline, the user and admin guides, ADR-0006); the readiness row on an offsite group owned by someone other than Sentinel's token says how pulls handle it (as the group's owner, never changed).

## [v3.43.11] - 2026-11-29

### Added
- **The night line names its open and failed guests:** under "Heute Nacht: …" on the Run tab of an active cluster stand "Offen: <name> (<vmid>) – <reason>; …" and "Fehlgeschlagen: …", all of them, wrapped, no cap. The reason comes from the database: the executor's last hold (node busy, slot full, held by a switch, …), how the last own run ended, the node being offline, the night window being over, a weekly guest due tonight, or "noch nicht an der Reihe".
- **Box "In PVE nicht mehr vorhanden" on the Run tab:** guests deleted in PVE whose backups remain, with the last backup, where the backups lie (PBS / datastore / namespace, snapshots, space where counted), and the note that Sentinel keeps these backups and never deletes them – to free the space remove the backup group in PBS by hand; prune no longer shrinks them.

### Changed
- **A guest no longer in PVE is not due.** One rule, from what the PVE sync stores: missing from the cluster's resources at the last successful sync, its node not offline, and that sync listed any guest at all. The planner no longer plans it (it was planned every night and held with "Der Gast existiert in PVE nicht mehr"), the night line does not count it as due or open, no emergency job covers it and the monitoring raises no "backup too old". A guest on an offline node is never "gone"; one that reappears with the same vmid is a normal guest again.
- **The Run tab shows the most important boxes first:** the status line and "Aktiver Betrieb", then the settings ("Ablauf"), then the timeline with the night summary; below them "Bereitschaft", "PVE prunt selbst", "In PVE nicht mehr vorhanden" and last the old jobs ("Geplante Jobs" with the collisions). "PVE prunt selbst" no longer stands above the settings. Only the order changed.

## [v3.43.10] - 2026-11-29

### Fixed
- The deploy step of the release pipeline no longer fails at random with "No DEPLOY_WEBHOOK variable" although the variable is set (a `grep -q` in a pipe under `pipefail`). No change to the application.

## [v3.43.9] - 2026-11-29

### Added
- **The Run tab says when its lists are cut:** under the decisions and the task list a line "Ältere Einträge nicht gezeigt (N weitere)" appears when the list is capped.
- **One line per night for an active cluster** above the decisions: "Heute Nacht: X von Y fälligen Gästen gesichert, Z laufen, W offen, F fehlgeschlagen" – nobody has to count rows.

### Fixed
- The progress ring of a running restore test stays round (it was squeezed into an ellipse beside long content).
- **No second plan of a guest right after its backup.** In the minute after a backup Sentinel had started ended, the plan was made before Sentinel had collected its result and planned the guest again; the guard held it ("Ein Backup dieses Gasts von Sentinel ist noch offen"), so nothing ran twice, but the Run tab showed an extra row. A backup that just ended now keeps its guest until its result is in; once it ended OK the guest counts as backed up tonight.
- **Held backup rows on the Run tab** read "nicht gestartet: <reason>" with their text instead of "ausgeführt – Ergebnis nicht erfasst" and a raw text key (such as `conductor.reason.own_open`).
- **A cluster held after PVE refused a start** names PVE and PVE's refusal, no longer "Der PBS hat dies in der letzten Stunde mangels Rechten abgelehnt".
- **An own verify Sentinel aborted** is listed as "von Sentinel abgebrochen" with the reason (for example "Ein Backup hat Vorrang auf einem langsamen Datastore"), not "Ausgang unbekannt". A task PBS reports aborted is no failure.
- **The Run box of an active cluster** says that Sentinel runs the cluster's backups, no longer "Der Cluster ist aus".
- **The start page line** counts an active cluster's own backups as real also when their datastore is in Dry-Run, beside the Dry-Run's part.
- **A backup or verify whose result Sentinel cannot collect** (its status unreadable, a start without answer) holds its node and a datastore slot for five minutes at most and is never counted twice beside PBS's own writer; after that only the guest itself waits for the result.
- **No no-op verify every other minute.** When PBS reports a newer verification of a snapshot than Sentinel had stored (or one it cannot read), the newer one counts. A verify PBS skipped entirely as recently verified holds the group back for 6 hours, without a notification.

### Changed
- **No verify start on a slow datastore during the backup night.** While a cluster backing up into a slow datastore is inside its night window and still has guests due there, Sentinel starts no new verify on it (it would be aborted for the next backup a minute later); verifies run once the night's backups there are through, or after the window. A running verify still yields to a backup as before. The rule holds only while backups are actually flowing into that datastore (one running, or one ended within 20 minutes) and only for guests that could start now (node online and not in maintenance, no retry pause); a cluster without a night window never triggers it.

## [v3.43.8] - 2026-11-29

### Fixed
- **PVE refused every backup start of an active cluster** ("notification-mode: value 'none' does not have a value in the enumeration"): PVE 9.2 does not accept `notification-mode=none` for a single backup. Sentinel no longer sends the parameter; PVE's own notification system reports these runs as it does for any backup.

## [v3.43.7] - 2026-11-29

### Fixed
- **No second verify right after the first.** When a verify (or GC) Sentinel had started ended, the next minute's plan was made before Sentinel had collected its result and started the same verify again; PBS then skipped every snapshot as recently verified, and Sentinel reported "Verify ohne Wirkung" and held the group back for 24 hours. A task that just ended now keeps its place until its result is in.
- **"Verify ohne Wirkung" only for a real no-op.** A verify where PBS rightly skipped every snapshot as recently verified no longer holds the group back and no longer notifies; the hold and the notification stay for a verify that ended OK yet left a snapshot unverified that PBS had to verify. Groups held back by today's double starts are free again after the update.

## [v3.43.6] - 2026-11-29

### Added
- In the diagram, a datastore Sentinel maintains itself (switched to active) carries the shield before its name.

## [v3.43.5] - 2026-11-29

### Added
- The shield and the datastore symbol of a cluster switched to active also stand in the cluster page's header, beside the sync button.

## [v3.43.4] - 2026-11-29

### Added
- **Beside the shield, a datastore symbol** on the start page shows whether Sentinel also maintains the datastores of the cluster's diagram (prune, GC, verify): in the logo's colours with a check when all of them are switched to active, dashed with an exclamation mark while some are still left to the PBS jobs; the tooltip names them and where to switch them.

## [v3.43.3] - 2026-11-29

### Changed
- The shield of a cluster switched to active wears the logo's colours (orange outline, steel check).

## [v3.43.2] - 2026-11-29

### Added
- **A shield before the cluster's name on the start page** marks a cluster whose backups Sentinel conducts (switched to active); the tooltip says so.

## [v3.43.1] - 2026-11-29

### Fixed
- **Switch to active was refused with "not in dry run"** for a cluster or datastore that had been put into dry run before its start time was recorded. Since there is no minimum time in dry run any more, the mode alone counts.

## [v3.43.0] - 2026-11-29

**Sentinel can now run the backups of a cluster you switch to active.** Opt-in per cluster, experimental: one vzdump per guest to its one target (`remove=0`, the guest's job options carried over, `notification-mode=none`), collision-free per node and datastore, restart-safe, with one retry; the cluster's backup jobs are switched off and remembered, Sentinel's own emergency backup jobs take over should it stop. Syncs and restore tests are not conducted yet.

### Added

- *Switch to active …* for a cluster (Run tab, box *Active operation*): a fresh checklist of what Sentinel's backups need (other rows shown, never blocking), ALL enabled backup jobs that will be switched off, one target per guest, a confirm list of every dropped second target, owner warnings, the emergency jobs to be created; *Hand back …* restores exactly what was remembered and reports what a human changed.
- Emergency backup jobs per target storage and cadence, moved forward while Sentinel runs (day ranges to the month end, checked with PVE's schedule analysis before every write).
- Pause / stop / continue per cluster; stop aborts only Sentinel's own running backups.
- Notifications: a failed own backup (with the cause, e.g. a target storage's keep limit), one without result, a guest that failed twice, an emergency job not pushed for two days. Sentinel's backups appear on their node's lane in the timeline.
- `docs/conductor-pve-api.md`: the PVE calls of stage 3 (schema, source, seen live).

### Changed

- A datastore flagged slow takes two concurrent backup writers like any other (operator decision 2026-11-29: incremental backups write little); the rule that a verify there yields to a backup stays.
- No minimum time in dry run before *Switch to active*, for a datastore and for a cluster: the operator removed the 24 h minimum on 2026-11-29. The datastore (or cluster) must be in dry run; looking at the dry run first is advice, not a gate.

## [v3.42.2] - 2026-11-29

### Fixed
- **"Switch off in PVE" on an object that keeps everything already** no longer answers "it is not (any more) as the box shows it. Reload the page." It says that PVE keeps everything there already and that there is nothing to do, and the card leaves the box at once instead of after the next sync.

## [v3.42.1] - 2026-11-29

### Fixed

- *PVE prunes by itself*: the box no longer shows a card with "cannot be determined" and an active *Switch off in PVE* button for every PBS storage when Sentinel's token lacks `Datastore.Allocate`. The sync now takes each storage's retention from the storage list, which the normal token may read; a storage whose retention is still unknown is named in one muted line under the cards, without a button, and no longer counts on the start page or at the Run tab. The readiness row *PVE storages without a keep limit* reads the same list.
- Readiness: the *To do* under *PVE token: rights for active operation* now names `proxmox-bootstrap.sh --conductor` (with `--dry-run` first) instead of the PBS command and the outdated note that the PVE script had no conductor mode; the PBS rows name only the PBS command.
- Readiness: the missing PBS rights are listed once each, also when two syncs pull into the same datastore.
- Run tab, *Scheduled jobs*: a PBS registered twice (one token per cluster) is listed once, with each job once.
- Readiness, offsite rows: "the group is owned by another user" is shown as a note (i), not as unknown (?).

## [v3.42.0] - 2026-11-29

**Sentinel can now conduct production, for the datastores you choose.** Until now Backup Sentinel was read-only towards Proxmox: it watched and reported, and the only thing it ever wrote was the restore test on its own scratch host. This release makes two exceptions, both an admin's decision: a PBS datastore an admin switches to *active*, where Sentinel then runs prune, garbage collection and verify itself instead of the scheduled jobs; and one PVE setting, `prune-backups=keep-all=1` on a PBS storage or backup job, changed only when an admin clicks *Switch off in PVE* for it. Nothing else is written to PVE or PBS. This is **opt-in per datastore and off by default**: nothing changes on an existing installation until an admin takes a datastore over, and a datastore only ever goes through *off → dry run → active*. Sentinel starts **no backups and no syncs** yet, never deletes a snapshot or a group by name, never aborts a garbage collection or a task it did not start, and does nothing on a datastore that is not active. The feature is **experimental** until it has run for some weeks on a pilot; start with one datastore you can restore from. The decision is in ADR-0006; how to set it up is in the admin guide, *Active operation per datastore*.

### Added
- **"Switch off in PVE" – Sentinel's first and only write to PVE.** Each card of the box *PVE prunes by itself* has a button (admins) that sets `prune-backups=keep-all=1` on that PBS storage or backup job, after a confirm box showing per namespace and cadence how many backups stay today and afterwards, with a warning when more stay afterwards or when nothing prunes there any more. The old value is remembered first and can be restored (also offered in a datastore's hand-back dialog, never automatic; only while `keep-all=1` is still there); a storage write carries PVE's digest; every write is audited old → new. If someone switches the retention on again in PVE, the box warns again and offers the button; the value it carries then is remembered in place of the old one, so a restore brings back the value a human set last. An older job from `vzdump.cron` and a storage or job with the legacy `maxfiles` are not changed (the card's button is greyed out and says to change it in PVE by hand). The rights come from `proxmox-bootstrap.sh --conductor` (adds `Datastore.Allocate` and `Sys.Modify` to Sentinel's PVE role; `--revoke`, `--dry-run`); a job's write also needs the right on its storage. Without them the button is greyed out with the reason; while the rights are not known yet the page does not wait for PVE and they are checked on the click. Migration 30.
- **"PVE prunes by itself" warning.** Where a PBS storage or a backup job in PVE carries its own retention (`prune-backups`, legacy `maxfiles`), PVE deletes old backups on the PBS after every backup, past Sentinel and the PBS prune jobs. The cluster's Run tab now shows a warning box for every such storage or job (its keep values, the guests it covers, and per namespace which rule decides: PVE, the PBS prune job or Sentinel's retention, or *not comparable* when they use different keep options), a marker at the tab and one line on the start page's cluster card, whatever the conductor's mode. Read-only, from the data of the regular sync. The takeover checklist lists each of them as a row to confirm (with an offer to adopt PVE's values for that namespace), and the readiness checklist flags them on active datastores.
- **Active operation per datastore.** In the datastore's window (the gear in the diagram) the fieldset *Active operation* offers *Switch to active …* after at least 24 hours of dry run. A checklist shows what blocks (the PBS answers, version 3.4 or newer, all tasks readable, the token's rights, no maintenance mode, the jobs, the retention per namespace), what is switched off (every enabled prune job, every verify job with a schedule, the GC schedule; nothing is deleted, each original is remembered before it is changed) and what retention Sentinel adopts. On an active datastore Sentinel prunes one group after each new snapshot with the retention that applies to it (never while a GC runs), starts a garbage collection when it is due and nothing else heavy runs (never aborted), and verifies one group at a time (on a *slow* datastore with one read thread, yielding to a backup by aborting only its own verify).
- **Retention is adopted from your prune jobs, and Sentinel refuses to be stricter without asking.** A prune job without `ns` covers every namespace of its datastore; its keep values become the daily and weekly retention of every namespace that has none of its own (the most generous value wins where several jobs cover one namespace). A job without any keep option, or a namespace no job covers, becomes **do not prune** (a new checkbox per namespace in the retention grid). Where Sentinel's own setting is not shown to keep at least what today's job keeps (the same options with values at least as high, or a simulation finds no loss: PBS's prune is not monotone, one more option can delete more), and where a retention merged from several sources could delete more than one of them, the row is marked *stricter than today's job* and the takeover is refused until you confirm that namespace explicitly (audited). Sub-namespaces of a pull target follow the offsite retention of their root.
- **Hand back.** *Hand back …* puts the datastore back to dry run, aborts Sentinel's own verifies (never a GC) and switches on exactly what was switched off. A job that was changed on the PBS in the meantime is not touched; it is reported, stays off, and *Mark as done* closes the item once you checked it.
- **Rights: `pbs-bootstrap.sh --conductor <store>… --cluster-slug <slug>`.** PBS has only built-in roles, and `Datastore.Modify` exists only in `DatastoreAdmin`; the mode gives the existing user and token that role on exactly the datastores named (never on `/` or `/datastore`), idempotent, printing each ACL line as *added* or *present*. It warns that the role could also delete snapshots and groups (Sentinel has no call that does). `--revoke` removes exactly those lines, `--dry-run` changes nothing. The readiness texts name the command.
- **Emergency prune jobs (dead-man's switch).** For every active datastore Sentinel keeps one prune job per namespace (marked as its own) with the most generous retention in force there, scheduled once, 7 days after Sentinel's last sign of life at 03:00 PBS time and moved forward every day while Sentinel runs. If Sentinel stays away the job fires once, not daily. No job is made for a namespace set to *do not prune*, whose retention is not certain, or whose groups' rules are mixed so that one job could delete more than a group's own rule; readiness lists those namespaces. A job that is wanted but missing on the PBS (it could not be created, or was deleted by hand) is a ✗ row *Emergency job missing*, and the takeover's notice says when the jobs are left to the next run. A job not pushed for more than 2 days is flagged and notified.
- **Pause, stop, continue and PBS maintenance.** A status line (top of the *Run* tab of a cluster that is in dry run or has a datastore in dry run or active, the start page while a switch is set or any datastore is active, *Settings → Run*) shows *Running*, *Paused until …* or *Stopped since …*. *Pause* (15 to 1440 minutes) starts nothing new and lets running tasks finish; *Stop* also aborts Sentinel's own running verifies (never a GC) and stops pushing the emergency jobs (an emergency job a hand-back could not remove is still removed); *Continue* ends either. *Prepare for maintenance* in a PBS's light dialog (default 2 hours) starts nothing new on that PBS, as source or as target of a sync, and says when it is probably free. Admin only, audited; the *Backup* item in the navigation carries a marker.
- **Protected snapshots follow their offsite copy.** A sync does not carry PBS's `protected` flag, so Sentinel protects the offsite copy of a snapshot that is protected on the backup target (a duty of the offsite datastore's switch; at most 20 per datastore per plan). It removes only protections it set itself, and only when the source snapshot still exists and is no longer protected. A protected snapshot without an offsite copy is listed in the readiness box and notified once.
- **The Run tab's timeline shows what Sentinel really did.** On a datastore switched to *active* the box (now titled *Run*, *Dry run* while only dry run is on) draws Sentinel's own tasks as solid bars in the kind's colour with a small *S* (failed: red; aborted or outcome unknown: faded, *S?*; prune and protection changes as ticks), drawn once even when the PBS task history has them too, and no hatched bars on that lane; the lane carries the word *active*. The headline has two parts (what Sentinel runs now, what it would run in dry run), and *Latest decisions* lists the executor's rows with their result (running, done, failed, aborted) or the reason an action was not started; successful prunes and protections fold into one line per hour, and held, failed and aborted rows are never cut from the list. The start page's line gains the real part.
- **Notifications:** a failed garbage collection, a corrupt snapshot found by Sentinel's verify (once per snapshot), a verify that ended with an error or without effect, an overdue garbage collection, an emergency prune job that ran or has not been pushed for 2 days, a protected snapshot without an offsite copy.
- **Readiness for active operation** gets a checklist per datastore and, per active namespace, a row when it has no emergency prune job (and why) or no retention (it is not pruned until it gets one). The row *Foreign duties on the datastores* turns *Missing* for an active datastore with a job of its own still enabled; a clean active datastore keeps its ✓ beside the findings of another one.
- **Groups that are not pruned** are counted in the Run tab's retention block per namespace: "N groups are not pruned (guests without a backup target)" – the old groups of a guest with no backup, a template or an unknown target, in the namespaces its cluster backs up into and their offsite copies (from the stored listing, no PBS call).
- Under the hood: migrations 26 to 31 (the connection that started a task; *do not prune*; the snapshots' `protected` flag; PVE storages' own retention; PVE's retention switched off by Sentinel; an index of the own tasks by datastore and start), all additive. Sentinel's own task records are kept for 90 days, its protect/unprotect records for good (the provenance of its protections). A single module may write to PBS and a single one to PVE, and a test fails if anything else in the application can reach a write call.

### Changed
- **A guest's retention override applies to its primary backup only.** Its offsite copy follows the retention of the namespace the sync writes into (that namespace's row, else the PBS's, the app's or the built-in offsite retention), with or without an override.
- **Texts that said "nothing is started"** (the intro of the *Run* box, the dry-run box) now say what is true in both situations: Sentinel starts no backups or syncs yet, and prune, GC and verify only on datastores that are switched to active. The readiness hint for missing rights names the bootstrap command instead of "this mode does not exist yet".
- **Verify on a datastore a sync writes into** always asks PBS to re-verify without its `ignore-verified` filter (a pulled copy carries the source's verification state, and the filter would skip it), for the one open snapshot or for the whole group.
- A cluster's mode stays `off` or `dry_run`; a datastore's mode cannot be changed from its form once it is active (only through *Hand back*).
- **German texts say "Dry-Run"** instead of "Trockenlauf" (and "Probelauf"): the mode, the box, the readiness rows, the docs. The English "dry run" is unchanged.
- The readiness group *For active operation* no longer says "(later)".
- Documentation: admin and user guides (German and English), the README, ADR-0006 and `docs/conductor-pbs-api.md` describe active operation.

### Fixed
- **A prune job's run no longer counts as a prune of every group of the datastore.** It marks the groups of the namespaces the job covers (`ns` and `max-depth`); when several prune jobs are enabled on the datastore a run marks nothing, because it cannot be attributed.

## [v3.41.2] - 2026-11-29

### Added
- **Start time and duration of the volume being copied offsite.** Hovering *offsite running* in the expanded row says since when and for how long ("Offsite running since 29.11. 08:04 (for 2 h 31 min)"), taken from the volume's `sync archive` line in the task log; a finished volume also shows how long it took. The marker's tooltip in the guest list says it as well ("volume 9 of 10 since 08:04 (2 h 31 min)"). Without timestamps in the log the guest's start time is shown.

### Changed
- **The offsite-sync arrows rotate.** The two chasing arrows (tag under the guest name, icon in the plan column, running volume in the expanded row) turn around their centre, one turn in about 1.6 s, instead of a flowing dash; no animation with *reduce motion*.

## [v3.41.1] - 2026-11-29

### Fixed
- **The offsite-sync marker did not appear.** The task log as the PBS API returns it puts a timestamp in front of every line, which the parser did not expect, so no running group was ever found. Both forms now read alike. The marker also uses the group's own start time ("running since") and shows when each volume was finished.

## [v3.41.0] - 2026-11-29

### Added
- **The guest list shows which guest is being synced offsite right now.** While a sync job of the pulling PBS copies a guest's snapshot, the *Backup → Offsite* column marks the row in blue (flowing arrow and the text *Offsite sync running*; icon only in the compact form), clearly apart from a running backup; the expanded row shows per volume *offsite ✓*, *offsite running* or *offsite pending*. Read from the sync task's log (read-only GETs, at most every 20 s per job), updated by the existing poll, visible to every role. For this the guest's disks now remember whether vzdump leaves them out (`backup=0`; filled by the next sync).

### Changed
- **The tooltip of the *Backup → Offsite* cell has two lines** when the guest has an offsite target: `Backup: <target> · <cadence>` and `Offsite: <offsite target>` (labels and screen readers read them separated by ". "). While the guest is synced offsite, the sync status is a third line.
- **Diagram *Backup targets and replication*: calmer PBS boxes.** In the header of a PBS box the gear now sits directly after the name (as at a datastore) and the maintenance light is always the last element, right-aligned at the top of the box (on a phone it may drop to its own line, still right-aligned). In a datastore row the name and its gear are line 1, the chips (*PVE · n VMs*, *Sync · n VMs*) line 2, then the sync lines.

## [v3.40.0] - 2026-11-29

### Added
- **Maintenance light per PBS.** In the diagram *Backup targets and replication* on the cluster page, every registered PBS box carries a badge with a word: *Free* (green), *Busy* (yellow), *Do not interrupt* (red) or *Unreadable* (grey). A click opens *Maintenance status*: what runs since when, what an interruption costs and what is due within the next hour. Green means nothing runs and nothing is due within the hour; yellow means only a verify of one group, a prune or a backup (cheap to redo); red means a sync (also when another PBS pulls from this one), a GC (an abort loses everything) or a restore. Read-only and visible to every role. It shows only while a cluster or datastore is in dry run and the last look is at most 5 minutes old; it cannot know what the PBS's own schedules or PVE's jobs will start later.
- **Readiness: new check *Foreign duties on the datastores* (admins).** Per datastore in dry run or active, it lists the enabled prune and verify jobs with a schedule and the GC schedule that do not carry Sentinel's mark in their comment. In dry run this is information; once a datastore is active it is *Missing* (Sentinel and the job would both work). The summary "N of M ready" no longer counts information rows.

### Changed
- **Dry run timeline: verify and re-check follow PBS more closely.** On a datastore flagged *slow*, a (virtual) verify now yields to a backup that is really running. The re-check age follows PBS's own rule (a snapshot is verified again once more than N full days have passed), and a snapshot whose verification failed is retried after 7 days.
- **Under the hood: preparation for Sentinel conducting prune, GC and verify itself (planned as v4.0.0; nothing is started yet, a datastore still cannot be set to active).** New tables for own tasks, switches and takeover (migration 25, additive); the observer reads the PBS datastore configuration (maintenance mode) and the GC status (two more read-only calls per PBS); the planner's verify and prune decisions carry their parameters; retention is resolved per backup group and fails closed (a group whose configuration is not certain is not pruned); the real plan and the dry-run plan are computed separately; `docs/conductor-pbs-api.md` lists the PBS API calls stage 2 will use.

## [v3.39.1] - 2026-11-29

### Fixed
- **A GC interval over 30 days no longer makes GC "always due".** The conductor reads 35 days of PBS task history, so a longer interval could never be satisfied from it. The interval is now limited to 1 to 30 days in the datastore dialog, the PBS dialog and Settings → Run, and a larger stored value counts as 30.
- **A snapshot a failed backup left behind is no backup.** An unfinished snapshot without a running task, for which the stored PBS task history shows a failed backup at that time, no longer counts as a successful backup.
- **A GC no longer starts while a prune runs on the datastore** (prune comes before GC).
- **The datastore dialog no longer resets *slow* on a partial request, and takes an offsite retention row only for a namespace a sync writes into** (as the Run tab already did).
- **Audit:** a failed audit write of the conductor routes is now logged instead of swallowed, the route entry names the cycle start, and the unused `POST /clusters/{slug}/backup-policy`, which wrote the expected backup kind without the cadence and without an audit entry, is removed (the guest box is the one place that sets a guest's backup frequency).
- Tests: the read-only scan now covers all of `app/services` and `app/web`; only the API client and the restore code may name a write function.

## [v3.39.0] - 2026-11-29

### Added
- **Run defaults are inherited, and you see where each one comes from.** The built-in numbers of the conductor (retention, GC interval, verify re-check age, start time, night end, weekly day, sync windows and weekly cycle, pulls per direction) are no longer constants only: they are the last link of a chain *guest → datastore/namespace → PBS → app → built-in*. An empty field inherits from the level above and shows the inherited value in grey; hover it and the tooltip names the source (*from PBS …*, *app default (Settings → Run)*, *built-in default*). A stored value that equals the inherited one still counts as stored. The cluster page, the dialogs and the dry-run observer resolve through the same functions, so what the page shows is what the planner uses.
- **Settings → tab *Run*:** the app defaults in four boxes (retention for daily guests, weekly guests and offsite copies; GC interval and verify re-check age; daily start, night end and weekly day; sync windows, weekly cycle and pulls per direction), each saved on its own, audited, with *reset to built-in default*.
- **A gear at each registered PBS box of the diagram** opens *Run – <PBS>*: pulls per direction, GC interval, verify re-check age and the retention of daily guests, weekly guests and offsite copies for all its datastores.
- **Retention in the cluster's *Run* tab** (box *Retention*, below the defaults): a grid per namespace the cluster backs up into and per offsite destination namespace, the same rows and the same grid as the datastore window (one shared macro and save function; saving returns to the tab).
- The Run tab's retention route writes only namespaces the cluster shows (an offsite row only for a namespace a sync writes into) and keeps a kind that was not posted; the audit entry names what was written. A route's cycle day without a time inherits the time. Source tooltips appear only on fields that really inherit.
- A route can inherit its windows and weekly cycle; the datastore window's GC interval and verify age can be left empty to inherit.

### Changed
- A guest's greyed retention fields in its inline box follow the chain and carry their source as tooltip; the selection dialog shows no grey values (mixed selection) and says that empty fields use each guest's default. A namespace a sync writes into has one retention for the offsite copies (row *Offsite copies*, stored in both of its columns).
- Cluster times, datastore GC interval and verify age, and a PBS's pull limit are stored empty (NULL) when they are not set: migration 24 turns stored numbers that equal the built-in value (18:30, 07:00, Friday, 7 days, 30 days, one pull) into *inherit* and keeps every other number, so no effective value changes. `conductor_pbs` gained `gc_interval_days`, `verify_recheck_days`, `retention_daily`, `retention_weekly` and `retention_offsite` (additive). The cluster's start time and night end are text fields (a time field cannot show a grey value).

## [v3.38.0] - 2026-11-28

### Added
- **Run tab: the box *Readiness* (admins only, read-only).** Below the *Dry run* box a checklist says, per cluster, what is ready and what is missing: *for the dry run* (every PBS of the diagram reachable with its token; the token may list all tasks, otherwise the datastores of that PBS are not planned; the running backups readable on every online node; every guest has a target or *no backup*, with the guests that have none named; mode of the cluster and datastores; the snapshots' verify state listed) and *for active operation (later)* (PVE 8.2 / PBS 3.4 or newer; the PVE and PBS token rights with every missing right named with its path; PBS storages in PVE that carry a keep limit; per offsite route the remote on the pulling PBS and the owner of the existing backup groups there, reported as a fact for the later stage; how many jobs still run through PVE/PBS). Each row has a mark with a word (*Ready*, *Missing*, *Unknown*) and, for a missing item, what to do; a summary line on top reads *Dry run: 5 of 6 ready · Active operation: 2 of 6 ready*. It only reads (GET, short timeouts), stores nothing, is loaded when the tab opens and reused for a minute; *Check again* asks the servers once more. One request that fails makes only its row *Unknown*; the checks run in parallel under a 20 s deadline. Ready rows are folded into one line per group (*N items ready*), a PBS that is not registered in Sentinel is listed once as a note, the mode is a note with counts, and error reasons are translated (the server's own text is the tooltip). `GET /clusters/<slug>/conductor/readiness-fragment` serves it (admins only).

## [v3.37.0] - 2026-11-28

### Added
- **Dry run: you see what Sentinel would do, next to what your jobs really do.** With a cluster or a datastore in *dry run*, the *Run* tab of the cluster page gets the box *Dry run* (below the settings, visible to everybody, read-only). It says what Sentinel would be running right now (*Sentinel would now be running 2 backups and 1 sync.*) and since when it records, then draws the last 24 and the next 12 hours: one lane per node and per datastore of the diagram, each with a row *Jobs today* (filled bars: backup, sync, verify, GC, prune as a tick; failed ones red) and a row *Sentinel* (hatched bars in the same colours: what Sentinel would have started, a red cut where it would have aborted). Hover or tab to a bar for the tooltip: guest, kind, from–to and how long, and for Sentinel's bars the reason as a sentence (*The daily backup is due.*, *A backup takes precedence on a slow datastore.*, …) with *estimated* for the end. Below the chart, a table lists the latest 30 decisions with the same sentences. Notes say what is missing: no decision yet (the first round runs within a minute), a PBS that cannot be read and why (for example the token lacks `Sys.Audit`), a node or cluster whose running backups cannot be read, a datastore whose verify state was not read yet. Nothing is started: the dry run only reads. The box is loaded when the *Run* tab opens (the cluster page itself carries only a placeholder) and refreshes once a minute while the tab is open; `GET /clusters/<slug>/conductor/run-fragment` serves it. The chart is one tab stop (arrow keys move between bars), a row shows at most 150 bars (the ones nearest to now), and a text list of the scheduled jobs of the last 24 hours sits under the table.
- **Dry run: Sentinel observes once a minute and records what it would start.** While a cluster or a datastore is in *dry run*, Sentinel reads once a minute the running tasks of each PBS and the running backups of each cluster in dry run (everything else comes from what the hourly sync already stores), lets the planner decide and records what it would start, with the reason (kept 14 days). **Nothing is started or changed on PVE or PBS**: it only reads. A PBS whose token may not list all tasks (a role without `Sys.Audit`) or that cannot be reached is not planned, and the box *Dry run* says so. Verification is counted per PBS: a copy pulled to the offsite side counts as verified there only after it was verified there. After this update, verify decisions for a datastore start once its next sync has listed the verification state of its snapshots (the box says *verify state not read yet* until then). While a dry run is on, the *Backup* item in the navigation carries a small ring as a marker.
- **Start page: a muted line in the card of each cluster in dry run** (*Dry run: Sentinel would now be running 2 backups and 1 sync.*, also for a cluster with only a datastore in dry run) under its name and symbols. A constant number of queries for all clusters.
- **ADR-0006** *Sentinel may conduct production (opt-in)*: why the conductor is opt-in per cluster and datastore (off, dry run, active), and what the later active mode needs.

### Changed
- The cluster and the datastore settings remember since when they are in dry run (`dry_run_since`, additive); the box says *Recording since …*.
## [v3.36.0] - 2026-11-28

### Changed
- **Cluster page: a guest's backup settings are in its expanded row.** The box *Backup settings* (before *Backup history*) holds target, cadence, offsite, fleecing and the own retention of that one guest, with its stored values and what *default* means for it (fleecing: what applies on the guest's node, or the cluster's storages when the node is unknown or offline). A click on the *Backup → Offsite* cell (or Enter/Space on it) no longer opens a dialog: it expands the row, scrolls to the box and focuses the first field; the *decide* link of the Run tab does the same. Saving returns to the Overview tab with the row open and a notice. Other roles see the values as one line. The dialog of the selection bar remains for several guests.
- **One cadence for monitoring and the conductor.** The cadence and *no backup* are written to the guest's expected backup kind as well (expected kind, warnings and the *w* marker follow), from the row and from the selection bar. The cadence always offers *automatic (detected: daily / weekly)*, *daily* and *weekly*; *automatic* follows what Sentinel detects from the backup jobs, is selected unless the guest has an explicit expected kind, and saving the form unchanged pins nothing. The expected kind changes only when the cadence is changed or *no backup* is switched on or off, never by saving fleecing, offsite or retention. Guests set to weekly or *no backup* in v3.34/v3.35 or at the old field keep that setting (carried over both ways by a one-time migration). The fleecing choices of a guest whose node is unknown or offline are the cluster's storages, and the server accepts exactly those.
- Opened details stack their boxes on phones, and the boxes are 12 px apart.

### Removed
- **The old *Backup frequency* field** above the history graphs of a guest (its job is done by the cadence in the new box), with its script and style.

## [v3.35.3] - 2026-11-28

### Fixed
- **Cluster page: the compact *Backup → Offsite* column has its header back.** In a window of 1200 px or wider the header of the compact column dropped onto the first row (its symbol and the sort arrow sat on top of the first guest's symbol, the header itself looked empty), because the column gave its sticky header cell another position. And in every second row the cell showed as a rounded box inside the striped row; the hover border now belongs to the button in the cell, the cell itself is plain.

## [v3.35.2] - 2026-11-28

### Fixed
- **Guest table: long names no longer blow up the rows, and the 30-day trend stays.** With long real names (VMs, nodes, storages, a PBS host name) the *Backup → Offsite* cell wrapped into five lines, VM and node names broke at hyphens and every row grew to about 180 px. Now the table makes room in steps, each only if the previous one does not fit: the plan column shows in full only when the whole table fits on one line without any wrapping (two lines at most, never wrapping inside one); then it is a symbol with the whole plan as its tooltip; then the table gets denser (thinner bars of the trend, less space between the cells, a narrower symbol column); then the date of the last backup is stacked on two lines and only now may columns wrap, all rows then having the same height; then the plan column is hidden; and only as the very last step is the trend shortened. VM and node names never break at a hyphen (only the markers *w*, *TPL*, *HA* drop to a second line, together); if nothing helps the table scrolls sideways. Routes are labelled with the PBS name as the diagram shows it (`<PBS>/<datastore>[/<namespace>]`, the host when no name is known), in the plan column and its tooltip, the default-offsite select, the guest dialog and the datastore dialog alike.

## [v3.35.1] - 2026-11-28

### Changed
- **Manual restore tests are documented in the Restore area; the cluster page has two tabs.** The *Restore* tab of the cluster page is gone: its list of recent restore tests repeated what the Restore area and the start page show, and its form belongs with the restore tests. The form *Document manual restore tests* is now on the Restore page below the run history (operators and admins): the guest list covers all clusters, grouped by cluster name, so one drill across clusters is one entry; everything is checked first and nothing is saved on a mistake. Below it, *Manually documented tests* lists the latest 20 across all clusters, so tests documented by hand stay visible. The cluster page keeps *Overview* and *Run*; a link ending in `#restore` opens *Overview*. The old address `/clusters/<slug>/restore-tests` still saves and now returns to the Restore page; the new `POST /restore/manual-tests` is an operator route like it.
- **Datastore dialog: the PBS comes first in the headline.** *Run – <PBS name> / <datastore>* (as the diagram names the PBS box, the host when no name is known), so datastores with the same name on different PBS are not mixed up.

## [v3.35.0] - 2026-11-28

### Changed
- **Cluster page: three tabs.** *Overview* (the diagram, the alert about unencrypted guests, the guest table), *Run* (the conductor box, the *Scheduled jobs* box) and *Restore* (latest restore tests, manual documentation). The heading and the stat tiles stay above. The tab is in the address (`#overview`, `#run`, `#restore`), saving returns to the same tab, and a dot marks a tab that needs attention (open decisions in *Run*, due restore tests in *Restore*). The tab script now serves the settings page and the cluster page alike.
- **Conductor: fleecing is a choice.** The default fleecing is a select of *off* and the storages that hold guest images (not PBS, not disabled); *Fleecing per node* offers each node *default (= …)*, *off* and the storages it can use. The same choice is in the guest dialog. A stored value that no longer exists stays selectable and is marked.
- **Conductor: offsite is a choice, and the routes exist without taking anything over.** The offsite routes of the pull sync jobs are stored at the end of every sync (windows and rate you edited stay). The default offsite and each guest offer every known route; without one the box says why.
- **Conductor: prefilled from the existing jobs.** As long as a cluster has no conductor settings stored, the selects show what the jobs imply (target, offsite, fleecing, fleecing of a node whose jobs differ) with a note; nothing is saved until you save. *Take over from jobs* also fills in the defaults that are not set yet.
- **Guest table: the *Backup → Offsite* cell edits the guest.** A click on the cell (admins) opens a dialog titled with the guest and showing its stored target, offsite, cadence, fleecing and retention (grey placeholders from the namespace). "Default" entries name what they mean now. The selection bar keeps editing several guests at once. A hint above the table says so.
- **Guest table: the column shrinks to an icon before it disappears.** When the window is too narrow for the 30-day trend, the *Backup → Offsite* column first becomes a small icon (tooltip with the whole plan, warning sign kept, click still edits); only if that does not fit is it hidden, and the trend is still shortened last.

## [v3.34.2] - 2026-11-28

### Fixed
- **Cluster page: the guest table keeps its 30-day trend.** Since v3.34.0 the new column *Backup → Offsite* took room, and in a window of about 1000 px the table made up for it by showing only 7 days of the bar chart. The trend is now the last thing to give way: first names wrap, then the *Backup → Offsite* column is hidden (the selection bar still edits those settings), and only when that is not enough are fewer days shown.

## [v3.34.1] - 2026-11-28

### Changed
- **Navigation: Backup has its own icon.** The Backup area shows a datastore symbol instead of the house.

## [v3.34.0] - 2026-11-28

### Added
- **Cluster page: backup conductor settings (admins).** A box *Run* sets the mode (off or dry run), the daily start (18:30), the night end (7:00), the weekday of weekly guests, the default target, the default offsite route and the default fleecing; *Take over from jobs* fills in targets, cadence, offsite, routes and the namespaces' retention from the existing PVE backup jobs and PBS prune and sync jobs, skipping guests with a conflict or settings of their own. The guest table gets one column *Backup → Offsite* with what applies to each guest (muted while it only follows the default, a warning sign for a conflict or a missing target), a checkbox per row and a bar to set target, offsite, cadence, fleecing or retention, or no backup, for exactly the selected guests. A gear at each datastore of a registered PBS in the diagram opens a window for the slow flag, the GC interval, the verify re-check, the mode, the namespaces' retention and the offsite routes (windows, weekly cycle start, rate limit). Nothing is started yet; only `off` and `dry_run` are accepted, the settings routes are admin-only and audit-logged.
## [v3.33.2] - 2026-11-28

### Changed
- **Cluster page: the "Scheduled jobs" box sits below the guest table**, right before the latest restore tests, instead of between the diagram and the table.

## [v3.33.1] - 2026-11-28

### Fixed
- **Settings: the change log no longer runs out of its box.** Old and new values such as token names have no space to break at, so the longest one set the table's least width and in a narrower window the table stuck out to the right. In these two columns a value may now break anywhere; time, user and key keep their words whole.

## [v3.33.0] - 2026-11-28

### Added
- **Cluster page: "Scheduled jobs" box.** Below the diagram it lists every scheduled job of the cluster (PVE backup jobs, and the sync, prune, verify and GC jobs of each PBS in the diagram) with target, schedule and a marker for disabled ones, and below that the collisions of the last 7 days, newest first: GC and verify at the same time, prune during a GC, more nodes writing to one datastore than allowed, a node running in two passes to different targets. Visible to every signed-in user.

### Changed
- **Navigation: three labelled areas.** The header now shows Backup, Restore and Reports as labelled items with the active one marked; notifications and settings stay icons. On narrow screens the labels hide and the icons remain.
- **Sentinel reads all scheduled jobs and the PBS task history.** Each sync stores the PVE backup jobs, the sync, prune and verify jobs and the GC schedules of every PBS, and the finished and running PBS tasks of the last days (kept for 35 days). Everything is read-only; a PBS whose token may not read one of the job lists keeps what was stored before and the sync log says so.

## [v3.32.1] - 2026-11-28

### Fixed
- **Settings: the labels "Namespace" and "Aliases" of a PBS connection no longer break in the middle of the word.** The label came out a pixel or two narrower than its text and field need (the field's width was a percentage of the label it sizes), and the box around it lets text break anywhere; the field now has its width as a fixed basis and the label stays on one line.

## [v3.32.0] - 2026-11-28

### Changed
- **Space per guest: counting is a matter of a second.** Counting the different chunks of a datastore took 16 to 20 s and up to 1.6 GB of memory at 16 million chunks, after every sync that read a new backup. Index files, the chunks per guest and the count now run on numpy (new dependency): 17 million chunks count in under a second, a snapshot of a guest with 11 million chunks is added in about a second. What is stored keeps its form.
- **The PVE bootstrap role includes `VM.Config.Disk`.** With it PVE returns how much a VM's disks occupy, which the finish estimate of a running backup uses. There is no read-only privilege for this; the docs say what it allows and how to do without it. On a cluster set up earlier, run the bootstrap again or add the privilege to the role `BackupSentinelBackupList`.

## [v3.31.0] - 2026-11-28

### Changed
- **No "full soon" warning for a datastore less than 50 % full.** The PBS extrapolates the last month linearly, so a datastore still mostly empty read as "full in a few days" after its first backups. Below 50 % in use its estimate no longer colours the ring, shows the date or the warning triangle, or sends a notification; the levels by usage (80 % / 90 %) are unchanged.

## [v3.30.10] - 2026-11-28

### Fixed
- **Space per guest: "the token may not read" no longer outlives its reason.** The note was only cleared by the first index file read, so a datastore without backups left to read (emptied, or only backups without disks) kept it. It now also goes when nothing is left to read.

## [v3.30.9] - 2026-11-28

### Removed
- **Space per guest: the count of the chunks that are a guest's alone.** Nothing has shown it since the "shared" column went (v3.30.3); a sync now only counts how many different chunks the guests of a datastore use together.

## [v3.30.8] - 2026-11-28

### Fixed
- **Space per guest: a backup without disks no longer counts as "not read yet".** A snapshot whose disks are all excluded from the backup has no index file; the list waited for it forever ("12 of 16"). It now counts as read, with no chunks.

## [v3.30.7] - 2026-11-28

### Removed
- **Re-rendering of restore logs in the old one-line form.** Runs recorded before the network diagnostics were written as a sectioned report stored them on one line; such a log is now shown as it is stored.

## [v3.30.6] - 2026-11-28

### Removed
- **Corrections for data and rights of earlier versions.** The migrations 1 to 9 only repaired data that versions before v3.12.2 had written (wrongly failed backups, duplicate PBS events, restore durations and links); they are applied and gone, their numbers stay taken. The bootstrap scripts no longer take back the roles `PVEDatastoreAdmin` (PVE) and `Admin` (PBS) that versions before v2.41.14 granted: on an installation that old, remove them by hand. A restore helper started before v3.23.0 is no longer accepted with the token of its address alone.

## [v3.30.5] - 2026-11-28

### Changed
- **Space per guest: the heading names the PBS** before the datastore, since the same datastore name can exist on several PBS.

## [v3.30.4] - 2026-11-28

### Fixed
- **Space per guest: a guest with a huge disk no longer keeps the others waiting.** Its index files (hundreds of MB per snapshot) used up the budget of every sync with a single snapshot, so the guests behind it were never read and the note "only n of m backups read" hardly moved. The guests with the smallest index files are now read first, and a sync reads about 1 GB of index files per PBS instead of 256 MB.

## [v3.30.3] - 2026-11-28

### Changed
- **Space per guest: size, in use, free.** Over the list stand the three figures of the datastore, across the width next to the circle; the circle's middle says how full it is. The column and the slice for what guests share are gone (it was a few gigabytes at most), which also makes the dialog narrower. A slice of the circle now is the figure of the guest's row.

### Fixed
- **Space per guest: the guests never take more than the datastore has in use.** On a datastore without a garbage collection the size was counted with 4 MiB per chunk, uncompressed, so the total could be well above what the PBS reports as in use. Where the estimate exceeds the use, a chunk now is the use divided by the chunks counted; the "?" says which basis the sizes have.

## [v3.30.2] - 2026-11-28

### Changed
- **Space per guest: every figure once, no empty middle.** The legend no longer repeats the guests (the coloured dots in the list name the slices) and the separate totals are gone: the circle's middle shows what the datastore has in use, next to it stand only shared, other use and free, and the counted total ends the list together with the number of guests. The dialog is as wide as its content, so the name column is no longer stretched.

## [v3.30.1] - 2026-11-28

### Changed
- **The PVE bootstrap creates the user `backup-sentinel@pve`** (was `backup-reports@pve`), like the PBS bootstrap since v3.29.2. A cluster registered earlier keeps working with its old user.

## [v3.30.0] - 2026-11-28

### Added
- **Space per guest: a circle and totals over the list.** The circle is the datastore's whole size, split into the six largest guests (what is theirs alone), the other guests, what guests share, other use and free room. Next to it: the counted total (every chunk once), what the PBS reports as in use, and free. Pointing at a slice or a legend line marks the guest's row in the list, pointing at a row marks its slice. The circle and totals stay in place while the list scrolls; the list ends with a total row.

### Changed
- The column "this guest alone" became "shared": with little shared between guests the two columns showed the same figures. It now shows only what a guest shares with others.

## [v3.29.3] - 2026-11-28

### Fixed
- **The PBS bootstrap grants `RemoteAudit` on `/remote`.** With the role `Audit` alone PBS lists neither the sync jobs that use a remote nor the remotes, so on a PBS bootstrapped since the switch from `Admin` to `Audit` the copies were missing from the backup diagram. On such a PBS run the onboarding command again, or grant the role by hand to user and token: `proxmox-backup-manager acl update /remote RemoteAudit --auth-id '<user or token>'`.

## [v3.29.2] - 2026-11-28

### Changed
- **The PBS bootstrap creates the user `backup-sentinel@pbs`** (was `backup-reports@pbs`). A PBS registered earlier keeps working with its old user. To move it, run the onboarding command again: it creates the new user and token and registers them; then remove the old user, its tokens and their permissions on the PBS (`proxmox-backup-manager user delete-token`, `acl update … --delete true`, `user remove`). The PVE side is unchanged.

## [v3.29.1] - 2026-11-28

### Changed
- **Space per guest: sortable, tighter.** A click on a heading sorts the list by guest, size, the guest's own share or number of backups. The bar is narrower so long guest names fit on one line, and the explanation moved behind the title as a "?".
- **The PBS bootstrap grants `DatastoreReader` on `/datastore`** next to `Audit` on `/`, so the space per guest works on a newly registered PBS. On a PBS set up earlier, run the script again or grant the role by hand.

### Fixed
- Tooltips inside an open dialog were drawn behind it.

## [v3.29.0] - 2026-11-28

### Changed
- **Space per guest is counted from the index files.** The list behind a datastore's ring summed what the remaining backups had uploaded (from the PBS task logs). That left out everything written by backups pruned since, so the figures were far too low: what it showed was growth, not usage. Now Backup Sentinel downloads each snapshot's index files once and counts per guest the chunks its snapshots need ("takes") and those no other guest of the datastore shares ("this guest alone", freed when its backups go). Counts are exact; sizes use the mean chunk on disk from the datastore's last garbage collection. No chunk is read; at most 256 MB of index files per PBS and sync.
- **New optional permission:** downloading index files needs the role `DatastoreReader` on the datastore for the PBS user and token (`Audit` is not enough). Without it the list says so; nothing else changes. See the admin docs, "Space per guest".

### Removed
- Reading backup task logs for the space per guest (table `pbs_backup_tasks`).

## [v3.28.0] — 2026-11-28

### Added

- Backup diagram: a click on a datastore's ring lists the guests with backups there and what their remaining backups take, largest first. PBS has no such figure, so it is an estimate from the PBS's backup task logs — per backup the uploaded data after compression, without the chunks the server already had. Copies made by a sync job count with what they took where they were backed up to. Each sync reads the logs of new backup tasks only (at most 150 per PBS and sync); no index file or chunk on the datastore is touched.

## [v3.27.4] — 2026-11-28

### Fixed

- Backup diagram: a datastore with a number in its name no longer stands before its plain sibling ("nas-pbs-site" now comes before "nas-pbs2-site"), in the box of the PBS and in the list of sync sources alike.
- Backup diagram: while a verification or garbage collection draws its ring around one datastore, the rings of the other datastores in the same box stay in line with it.

## [v3.27.3] — 2026-11-27

### Fixed

- Settings failed to open (HTTP 500) when a selected target storage had been removed on the restore host: the row kept for it lacked the usage figures the two-line storage table reads (since v3.25.0). Such a storage is listed again as "not visible right now".

### Added

- Settings → Restore server: a storage the host no longer has can be taken out of the list with "Remove".

## [v3.27.2] — 2026-11-26

### Changed

- Settings → Restore server: the average of a running test stands under the performance bar as a plain rate, without the "⌀" before it; "Cancel" follows it at the right end of the line.

## [v3.27.1] — 2026-11-26

### Fixed

- **Nothing was drawn during the warm-up of a performance test.** With fio's own `--ramp_time` the status line carries no rate while it warms up, so the curve stayed empty for the first minute. Warm-up and measurement are now two fio runs, one right after the other (the measured one starts only if the warm-up ended well): the rate comes through both, the warm-up stretch of the curve is there, dashed, and the result still leaves the first minute out.
- Stopping a test could kill the very shell that was to free the test volume afterwards (its command line matched the pattern it searched for); the volume was then only freed at the next test.

### Changed

- During the warm-up the average under the performance bar and the bar itself show what is written so far, greyed — it does not count yet.

## [v3.27.0] — 2026-11-26

### Changed

- **A running performance test updates every second** instead of every five: progress, remaining time, the throughput curve and the average. The app reads fio's state once a second over the SSH connection it holds open anyway, and the page asks once a second while a test runs.
- "Cancel" stands where "Test" stands otherwise — beside the average under the performance bar of the storage being tested.

## [v3.26.4] — 2026-11-26

### Changed

- Settings → Restore server: the line under the progress bar of a running test holds percentage and remaining time only, so "Cancel" fits beside it. The rate is in the average under the performance bar and under the pointer in the curve.

## [v3.26.3] — 2026-11-26

### Changed

- Settings → Restore server: under the performance bar of a storage being tested stands the average measured so far ("⌀ 712 MB/s") once the warm-up minute is over, instead of just "running…".

### Fixed

- Rates shown while a test runs (current rate, the value under the pointer, the average) were scaled by 1000, the result afterwards by 1024 — the same test read about 5 % higher while it ran. Both use 1024 now.

## [v3.26.2] — 2026-11-26

### Changed

- Settings → Restore server: the warm-up stretch of a running test's throughput curve is drawn as a dashed line instead of a shaded block; what is measured follows as a solid line with the area under it.

## [v3.26.1] — 2026-11-26

### Fixed

- **A performance test stood at 0 % during its warm-up.** Since v3.25.0 fio warms up for a minute, and while it does its status line carries no percentage — the app took its progress from that line and showed nothing. Percentage and remaining time now come from the clock (the test lasts a fixed time), so the bar moves from the first poll on; from fio's line only the current rate is read.

## [v3.26.0] — 2026-11-26

### Changed

- **Settings → Restore server: the write performance is a bar, with what it means for a restore.** Turtle, hare and the track between them are gone. The performance is now the same kind of bar as the capacity beside it, in the accent colour, from 0 to the end of a scale all storages share (1 GB/s, further only when one is faster). Underneath: the measured rate and how long one terabyte takes at it ("1 TB in about 23 min"), then the "Test" button. While a storage is tested the bar shows the average measured so far, the warm-up left out.
- **A running test: "Cancel" stands under the progress bar, the throughput curve takes the whole height.** Percentage, current rate and remaining time are one line under the bar again, with "Cancel" at its end; the curve beside it is as tall as bar and text together.

## [v3.25.0] — 2026-11-26

### Changed

- **The performance test of a restore storage warms up for a minute before it measures.** A storage writes faster while its caches and write buffers are still empty; that burst went into the result and made it look better than what a restore gets over its whole length. fio now writes for 60 seconds first (`--ramp_time`) and measures the 5 minutes after that, so a test takes about 6 minutes. While it runs, the warm-up is marked: "warm-up" stands before the percentage, its stretch of the throughput curve is shaded and named under the pointer, and the dot on the track — the average so far — counts only what came after it. Results measured before this update include the first minute; test again to compare.

## [v3.24.5] — 2026-11-26

### Changed

- Settings → Restore server: while a storage is tested, the dot on the turtle-and-hare track stands at the average of the rates measured so far and moves with every new sample, instead of jumping to the current rate.

## [v3.24.4] — 2026-11-26

### Fixed

- **A performance test cut off by an app restart stayed "running" for ever.** The test runs in a thread of the app; after a restart (an update) the thread was gone but its marker was not: the page showed the last percentage, "Cancel" did nothing — it only asked that thread to stop — and no other test could be started. Such a test is now released at the start of the app, when the page asks for its state, before a new test and on "Cancel"; the fio it left on the restore host is stopped and its test volume freed. The last measured rate stays.
- **The throughput curve of a running test starts at 0.** It was scaled between its lowest and highest sample, so a dip of a few percent looked like a collapse. It now stands on its zero line, which is drawn, with the area below filled.

### Changed

- Settings → Restore server, while a test runs: a light sweeps along the progress bar, so it shows that something is happening when the percentage stands still; the pointer over the throughput curve shows the rate at that point; the "Test" buttons of the other storages are nearly invisible while they cannot be used; the line at the left of the running test is gone.

## [v3.24.3] — 2026-11-26

### Changed

- Settings → Restore server: the turtle-and-hare track no longer carries a tooltip explaining its scale.

## [v3.24.2] — 2026-11-26

### Changed

- **Settings → Restore server: the dot on the turtle-and-hare track follows a running test.** While a storage is tested the dot shows the rate measured so far instead of staying at the last result.

## [v3.24.1] — 2026-11-26

### Fixed

- **Settings → Restore server: a running performance test sits with its storage.** Its line ran below the storage over the whole width, with the progress bar squeezed to a stub and nothing saying which storage it belonged to. Now it is a second pair of meters inside the storage's own block, set off by a line at the left: the progress bar exactly as long as the capacity bar above it, with percentage and remaining time underneath; beside it the rate curve as wide as the turtle-and-hare track, with the current rate and "Cancel" underneath.

## [v3.24.0] — 2026-11-26

### Changed

- **Settings → Restore server: the target storages take two lines each, and the write performance is a race between turtle and hare.** The table had seven columns in half a row and ran out of its box. Now the first line holds the name, what the storage takes (VM / CT) and the disk type; below it two equally wide meters, each with its figures underneath: how full the storage is (used · free), and how fast it writes — a track from the turtle at 0 to the hare at the end of the scale, with a dot where the storage stands. The scale is the same for every storage (0 to 1 GB/s, further only when one is faster), so the positions compare. The test is a button labelled "Test" beside the measured rate again, no longer a small gauge symbol. In a narrow window the two meters go one below the other instead of running out of the card.

### Fixed

- The target storages no longer stick out of their box on the right.

## [v3.23.0] — 2026-11-26

### Changed

- **Certificates are a lock beside each host, not a list of their own.** Under Settings → Clusters every PVE and PBS (and the restore host, beside its API token) carries a lock: green once a certificate is remembered for it, grey before the first contact, red while it presents a different one. Hovering shows where the trust comes from, since when, and the fingerprint. A host that presents a different certificate gets a line below it with the new fingerprint and the two decisions. The "Certificates" box is gone; "New cluster" and the NIST box share its row.
- **A request without a signed-in user is refused (401).** So far the app took whatever reached its port: without roles as admin. Now everything except the health check, the metrics and the bootstrap endpoints needs the user OAuth2-Proxy forwards (`X-Forwarded-Email` / `-User` / `-Preferred-Username`). Nothing changes behind the proxy as shipped. To run the app locally without a proxy set `BSENTINEL_ALLOW_ANONYMOUS=true` (`./scripts/dev.sh` does); the app logs a warning at the start while it is set.

### Security

- **The restore helper's token is a different one for every run.** It was derived from the helper's management address alone, and those addresses are reused — a token read off the management network (the agent speaks plain http) stayed valid for every later helper at that address. A restore test running through the update keeps working.
- **The Gotify token is sent as a header** (`X-Gotify-Key`), no longer in the URL, where proxies and access logs keep it. A Gotify URL that is not `http(s)://` is not called.
- **`/healthz` no longer says why the database is down.** The driver's message (host, user) went to anyone who asked; it is in the app log now, the response says `"database": "unreachable"`.
- **An unknown mail encryption setting sends nothing** instead of falling back to an unencrypted login; the form stores only SSL/TLS, STARTTLS or none.
- **The fields of the PVE onboarding call are bounded** like those of the PBS one.

### Fixed

- "Remove PBS" kept its width when the row beside it holds long text.

## [v3.22.2] — 2026-11-26

### Security

- **A signed-in user could make themselves admin when roles are in use.** The app read the user and the groups from the `X-Forwarded-*` headers and from `X-Auth-Request-*`. OAuth2-Proxy removes and sets only the former on a request; `X-Auth-Request-*` are its response headers and reached the app as the client sent them — so `X-Auth-Request-Groups: <an admin group>` was enough. Only `X-Forwarded-Email`, `X-Forwarded-User`, `X-Forwarded-Preferred-Username` and `X-Forwarded-Groups` are read now, also for the name in the audit log. Affected: installations with `BSENTINEL_ADMINS` / `BSENTINEL_OPERATORS` set; without roles every signed-in user is admin anyway. If you put something other than OAuth2-Proxy in front that passes the identity only as `X-Auth-Request-*`, have it set the `X-Forwarded-*` headers.
- **A host with a CA-signed certificate could be impersonated with a self-signed one.** Nothing was remembered for a host a certificate authority vouched for, so a certificate no authority vouches for counted as a first contact: it was pinned and the API token sent. Such hosts are now remembered as "verified by a certificate authority" (Settings → Certificates, with the fingerprint; renewals update it by themselves), and a certificate without a CA behind it is refused like any changed certificate until an admin accepts it. The hosts are recorded on the first sync after the update.
- **The API token is never sent over plain http.** A cluster could be created with an `http://` API URL (a PBS could not). The form refuses that now, and a URL stored earlier is refused at the request, before the token goes out.

### Fixed

- A refused cluster form shows the reason instead of `[object Object]`.

## [v3.22.1] — 2026-11-26

### Fixed

- **A garbage collection or verify on a datastore that holds nothing of the cluster is no longer shown.** The PBS symbol moved, and its tooltip listed the task, for every datastore of the PBS — also for ones the cluster neither backs up to nor has synced copies on. Now only the datastores in the cluster's diagram count; tasks on other datastores are ignored and their logs are not read.

## [v3.22.0] — 2026-11-26

### Added

- **Garbage collection and verify running on a PBS are visible.** The PBS symbol moves while its PBS is busy with itself — the top disc turns during a garbage collection, a line scans through it during a verify, and an arc per running kind circles the symbol — in the cluster diagram and on the overview. In the diagram the datastore concerned gets a thin progress ring around its usage ring: solid for verify, dashed for garbage collection, each in a colour of its own (`--verify`, `--gc`; override them in your own CSS if they clash with your theme). The tooltip gives start and running time, the progress as PBS logs it (verify: percentage, finished out of all groups, the group being checked; garbage collection: phase, percentage, index files or chunks) and how long the last run of the same job took. Shown are verification jobs, manually started verifications of a datastore, namespace, group or snapshot, and garbage collections; prune jobs are not.
- The expected end of a verify is extrapolated from the pace so far and marked as such. It is rough: PBS counts groups, not data, and skips recently verified snapshots. A garbage collection gets no estimate — each of its phases counts from 0 to 100 % on its own — only the last run's duration.
- No new rights are needed: the `Audit` role the PBS token already has covers the task list and the task logs.

### Changed

- **Nothing is polled for a page nobody looks at.** The new display asks the PBS only from an open, visible page: every 30 s, each PBS once at most however many pages are open, nothing during page rendering (pages draw from the last known state), and nothing at all without an open page. A PBS that does not answer is left alone for five minutes. The existing live polls — running backups and running replications — now pause in a background tab as well and resume when the tab is shown again.

## [v3.21.6] — 2026-11-25

### Fixed

- **Settings no longer times out when a storage on the restore host hangs** (a "502 Bad Gateway" from the reverse proxy after 30 s, nothing unusual in the app log). The page lists the restore host's storages while it renders, and PVE answers the node's storage status only after 30 s (HTTP 596) when one storage — say a PBS whose datastore does not respond — hangs. Each of these calls now waits 5 s at most; the list then comes from the datacenter configuration, which PVE reads without asking any storage (same rows, no usage figures). If the host does not answer at all, the page skips the SSH check for fio as well instead of waiting for that too.

## [v3.21.5] — 2026-11-24

### Fixed

- **The app no longer runs out of file descriptors after about a day with a restore server configured** ("Internal Server Error" on every page, `OSError: [Errno 24] Too many open files` in the log). Every check of the restore host opened an SSH connection and left closing it to the SSH library; since the dependency update in v3.20.3 (paramiko 3 → 5) the library no longer does that, so each connection and its thread stayed until the process hit its limit of open files. The connection is now closed together with the object that opened it. If you run v3.20.3 – v3.21.4 with a restore server, update; a restart of the container helps until then.

## [v3.21.4] — 2026-11-23

### Security

- **The Content-Security-Policy no longer allows inline scripts or styles.** It is now `script-src 'self'; style-src 'self'`, without `unsafe-inline`: markup that found its way into a page could not run code or restyle it. For that the pages carry no inline script, event handler, style block or style attribute any more — scripts moved into the script files, translations reach them as a JSON data block, the colours and own CSS from Settings → Appearance are served as `/theme.css`, and values from the data (a bar's width, a ring's percentage) are written as `data-css-*` and set by a script. A test keeps the templates that way.
- The report preview and the weekly-mail preview are standalone documents whose styles must be inline (PDF renderer, mail clients). They get a policy of their own that allows inline styles but no script at all.

## [v3.21.3] — 2026-11-23

### Changed

- **Settings → Clusters: "Certificates" sits beside "New cluster", the NIST box below** over the full width. Pinned certificates are a compact list per host (fingerprint on its own lines) instead of a table, so they fit the half-width box.

## [v3.21.2] — 2026-11-23

### Fixed

- **`backup.sh` no longer warns on every run** when `BACKUP_AGE_RECIPIENT` is not set (since v3.20.0). Under cron that meant a mail per run, although an unencrypted dump is fine when the backup directory is copied off the host by a tool that encrypts itself.

## [v3.21.1] — 2026-11-23

### Changed

- **Settings → Clusters: layout.** "New cluster" took two thirds of the row and squeezed the box beside it; both are now equally wide. "Certificates" has its own full-width row, with the fingerprint on one line under the host name, so it can be compared by eye.
- **Certificates, empty list.** "No certificate pinned yet" read like something was missing. With CA-signed certificates everywhere nothing is pinned, and the box now says so, without an empty table.

## [v3.21.0] — 2026-11-23

### Added

- **Certificate pinning for PVE and PBS.** Self-signed Proxmox certificates used to need `BSENTINEL_INSECURE_SSL=true`, which switched verification off for every host — anyone in the path could read the API tokens. Now a certificate no CA vouches for is remembered by its SHA-256 fingerprint on first contact, per host and port, and only that certificate is accepted afterwards. A different one is refused before an API token is sent, and the sync says why. A fingerprint equal to the one the bootstrap script read on the host is marked as confirmed by it. CA-signed certificates are verified as before and need no pin.
- **Settings → Clusters → Certificates** lists the pinned fingerprints with origin and date; a changed certificate appears there with "Accept the new certificate" and "Dismiss the report" (admin). All of it is in the audit log.

### Changed

- **`BSENTINEL_INSECURE_SSL=true` no longer disables verification.** It now means report-only: certificates are pinned, a change is recorded and shown, but the connection still goes ahead. Installations that have it set keep working unchanged after the update; once the list shows every host without a report, remove the variable to enforce the pins.

## [v3.20.3] — 2026-11-23

### Security

- **Dependencies with known vulnerabilities updated**, as reported by the new `pip-audit` job: `python-multipart` 0.0.26 → 0.0.34 (denial of service in form parsing), `cryptography` 46.0.7 → 50.0.2 (bundled OpenSSL, certificate verification), `paramiko` 3.5.1 → 5.1.0 (SHA-1 with RSA keys). Stored secrets stay readable — the Fernet format is unchanged. SSH to the restore host was tested against a real SSH server with Ed25519 and RSA keys, SFTP and a changed host key.

### Fixed

- **SSH host-key check failed on a port other than 22.** The pinned key was stored under the host name, but for another port the client looks it up as `[host]:port`, so every connection was refused as "not found in known_hosts".

## [v3.20.2] — 2026-11-23

### Changed

- **Only release tags are deployed.** The GitLab deploy job runs for tags `vX.Y.Z` instead of every push to `main`, and `deploy.sh` checks out the newest release tag on `main`. A commit on `main` without a tag no longer reaches the server.
- **Signed releases (opt-in).** If `/etc/backup-sentinel/allowed_signers` exists on the server, `deploy.sh` deploys a release only when its tag carries a valid signature of a key listed there — checked by the previously deployed script, before anything of the new release is checked out. The file is outside the repository, so write access to the repository alone is not enough.
- **Build before swap.** `deploy.sh` stopped the stack, then built; a failed build left the installation down. It now builds first and replaces the containers afterwards.
- **Base images are pinned by digest** (`python:3.14-slim`, `alpine:3.20`); Dependabot raises them.

### Added

- **`pip-audit` in the GitLab pipeline** reports known vulnerabilities in the pinned dependencies (reported, not blocking). CodeQL keeps running on GitHub.
- **Admin docs: "Protecting the restore host"** — what the host holds, what Backup Sentinel secures itself, and what operations must ensure; and "Hardened deploy chain".

## [v3.20.1] — 2026-11-23

### Fixed

- **A start with a different `BSENTINEL_SECRET_KEY` damaged the stored API tokens.** v3.20.0 took a token it could not decrypt for plaintext and encrypted it once more with the new key; every further key change added a layer, and all PVE/PBS calls answered 401 because the ciphertext was sent as the token. Now a value encrypted with an unknown key is recognised as such without a key, left untouched and named in the log (`BSENTINEL_SECRET_KEY does not fit …`); it is never wrapped again and never sent out — the connection simply has no token until the right key is back.
- **Repair and key change: `BSENTINEL_SECRET_KEY_OLD`.** With the previous key(s) listed there, the next start opens every layer with whichever key fits and stores each secret once, under the current key — this also undoes the layers v3.20.0 added. It covers the PVE/PBS tokens, enrollment secrets, restore-server credentials, SMTP password and Gotify token. The audit-log chain verifies entries written under a previous key while that key is listed.

## [v3.20.0] — 2026-11-23

Security hardening after a review of the application. **Before updating:** the PBS onboarding command changes (see below), and `BSENTINEL_SECRET_KEY` now also protects the PVE/PBS API tokens — keep a copy of it outside the server.

### Added

- **Roles: viewer, operator, admin.** Until now every signed-in user could do everything. `BSENTINEL_ADMINS` and `BSENTINEL_OPERATORS` list e-mail addresses, user names or IdP groups (from `X-Forwarded-Groups`). Operators start syncs and restore tests, record manual tests and create interim reports; settings, clusters, targets and deleting reports need admin; everyone else reads. Any state-changing route not listed for operators needs admin. With both lists empty nothing changes: every signed-in user is admin.
- **Archived reports carry SHA-256 checksums.** Recorded when a report is written (existing reports once at start), shown as a tooltip in the archive and checked on every download: a file that was changed is marked ⚠ and no longer handed out.
- **The audit log is append-only and chained.** The database refuses UPDATE, DELETE and TRUNCATE on it, and every entry carries a hash over itself and the entry before, keyed with `BSENTINEL_SECRET_KEY`. Settings → Audit shows whether the chain holds, or at which entry it breaks. Creating and deleting reports (with checksum and user) and renewing an enrollment command are now logged.
- **`backup.sh` can encrypt the dump** to an age public key (`BACKUP_AGE_RECIPIENT`); without it the script warns. The backup directory is now readable by its owner only.

### Changed

- **PVE and PBS API tokens and enrollment secrets are stored encrypted.** They were plaintext in the database; only the SMTP password, Gotify token and restore-server credentials were encrypted. Existing values are encrypted at the first start. A value that cannot be encrypted is no longer stored in plaintext as a fallback.
- **Enrollment secrets expire after 24 hours**, and the PBS registration is a POST with a JSON body — the token and the secret no longer appear in the URL, where proxies log them. Settings shows the PBS command only while it is valid, otherwise a button that creates a new one (the old one stops working). **Secrets issued before this update count as expired; an old copy of the PBS command or script no longer works.** The comparison is constant-time, and only `https://` PBS URLs are accepted.
- **The restore helper agent requires a token and no longer accepts a config text.** It took any dnsmasq config from anyone who could reach its port on the management network. The app now sends a bearer token derived from `BSENTINEL_SECRET_KEY`, and the agent builds the config itself from a validated IPv4 address and netmask. A new helper template is uploaded automatically.
- **Deleting an archived report needs admin** and leaves an audit entry.
- `SECURITY.md` named 2.x as the supported version; it is 3.x.

## [v3.19.14] — 2026-11-22

### Fixed

- **Restore coverage on the dashboard counted a still-valid test as missing.** A test that expires within the next 30 days (14 for shorter intervals) shows the heads-up "due in N d" but is valid. "Fällig" already ignored that heads-up; coverage and "Getestet" did not, so 84/88 = 95 % although only 2 VMs were due. Such a VM now counts as covered (here 86/88 = 97 %), as in the NIS2 report. The percentage is also truncated instead of rounded to a decimal first, so it never shows 100 % while a VM is missing.

## [v3.19.13] — 2026-11-22

### Changed

- **Neutral default theme.** The default was the brand design of the installation Backup Sentinel was developed for. It is now a neutral preset: slate topbar and text, blue main action, teal for running backups, light grey background. The branded preset is gone. An installation that used it falls back to the neutral preset; its own colours go into the four base colours and, for anything else, the new custom CSS. The PDF report's neutral surfaces follow suit.

### Added

- **Custom CSS (Settings → Appearance).** Added after the theme colours, e.g. for your own border or dark-mode tones. At most 20,000 characters and no `</` (it is inlined in the page). "Reset to preset" keeps it; the PDF report does not use it.

## [v3.19.12] — 2026-11-22

### Changed

- **The report archive is rebuilt once more** with the v3.19.11 cluster page, so archived cluster PDFs with long VM names no longer carry a near-empty second page.

## [v3.19.11] — 2026-11-22

### Fixed

- **NIS2 cluster page: longer VM names no longer push it onto a second page.** The checks of a restore test shared the row with the VM name; a longer name squeezed them into several lines until the last test spilled over. On the cluster page the checks now sit on their own line under each test, so the height no longer depends on the name, and the sections sit a little closer together.

## [v3.19.10] — 2026-11-22

### Changed

- **Archive: cluster buttons in alphabetical order.** They followed the order in which the PDFs were written.
- **Neutral names throughout the repository.** Tests, sample data, docs and this changelog used real site, host and VM names, internal addresses and domains of the installation Backup Sentinel was developed for. They now use neutral demo names (`pve-berlin`, `pbs-hamburg`, …) and example addresses. The documentation screenshots were taken from real data; they are now rendered from the demo data, and the restore screenshots, which had no demo equivalent, were removed.

## [v3.19.9] — 2026-11-22

### Changed

- **Changing "NIS2 evidence from" rebuilds the archive right away**, in the background, instead of with the next sync up to an hour later.

## [v3.19.8] — 2026-11-22

### Added

- **"NIS2 evidence from" per cluster (Settings → Cluster).** The first month the NIS2 report measures for a cluster. VMs that moved in later brought older snapshots, and the report then counted them for months in which the cluster was still empty. Before that month the cluster appears in no report and gets no cluster PDF; a month without any measured VM gets no report at all. A change recreates the archive's monthly reports with the next sync, without email; interim reports stay.

## [v3.19.7] — 2026-11-22

### Changed

- **The report archive is rebuilt in the new layout.** Reports archived before still had the old content, signature lines included. After this update, Backup Sentinel replaces every report in the old layout once (interim reports too, the monthly report supersedes them) and reconstructs the monthly report of every finished month since recording began. No emails are sent for these. Archived reports now store their layout version; raising it rebuilds the archive once again.

### Fixed

- **NIS2 report: no gaps before a cluster was added.** Measurement started at the oldest snapshot still on PBS. Before a cluster was added, though, only what retention left over is known, so the months before showed huge gaps that never were. Measurement now starts when the cluster was added to Backup Sentinel, in reports and in the 12-month trend.

## [v3.19.6] — 2026-11-22

### Changed

- **NIS2 report: weekly backed-up VMs count by the month.** They are backed up weekly because they are nearly stateless, so measuring them against an hourly RPO only spoiled the statistics. One successful backup in the month now covers the whole month. Without one, the whole month is a single gap, shown with "1 month" as its RPO. While the month is still running (interim report), a last backup no older than 31 days also counts, so a weekly VM isn't flagged on the 3rd of the month. Daily VMs keep the RPO + 12 h rule.

## [v3.19.5] — 2026-11-22

### Changed

- **NIS2 report: chart axes always start at 0.** v3.19.4 scaled the continuity trend to 98–100 %. A cut y-axis distorts every chart, so both trends now run from 0 to 100 % (grid at 0, 50, 100), on every page.
- **NIS2 report: every cluster page has its own 12-month trend.** The per-cluster PDF and the cluster preview lacked it; only the overview had one. Both figures now sit under the rings. To keep the page to one sheet, the cluster page shows at most three gaps, three due tests and three restore tests; the rest is in the appendix as before.

### Fixed

- **A documented test's recovery type showed its raw value.** "full" now reads "vollständiger Restore" (and partial / file accordingly).

## [v3.19.4] — 2026-11-22

### Changed

- **NIS2 report: the continuity trend looks like the mockup again.** Its scale was fixed at 95–100 %, so the line lay flat along the top. It now starts one whole number below the lowest value or the target (e.g. 98–99–100), with a grid line per whole percent. Both trend lines are drawn with exact values, truncated to hundredths, never rounded up, instead of the printed whole numbers that made them climb in steps. The printed figures don't change.

## [v3.19.3] — 2026-11-22

### Changed

- **NIS2 report: no acknowledgement and signature lines.** The overview page and the per-cluster PDFs no longer have them. The two 12-month trends use the space instead, and get smaller again as more cluster rows need room.

## [v3.19.2] — 2026-11-22

### Changed

- **NIS2 report: superseded attempts are left out entirely.** A restore attempt that did not fully pass, followed by a passed test of the same VM in the same month, no longer appears in the appendix log either. It used to stay there greyed out, which added nothing and made the log harder to read.

## [v3.19.1] — 2026-11-22

### Changed

- **NIS2 report: a failed attempt followed by a pass no longer counts.** If a restore attempt did not fully pass (failed, error, cancelled or limited) and the same VM passed a test later in the same month, the earlier attempt drops out of the test figures, the verdict and the cluster page. It stays in the appendix log, greyed out and marked "superseded by the passed test of …".
- **NIS2 report: the test log lists every check.** Each attempt shows every check it ran with its result: ICMP, ARP and each TCP port in numeric order, ✓ or ✗. Before, only the passed ones were listed. The trigger column (manual/scheduled) is gone.
- **NIS2 report: the snapshot column shows only the snapshot's date.** The PBS/datastore source is gone, and with it the cut-off text.
- **NIS2 report: no failure details.** Failure reasons and log lines are not in the report.

## [v3.19.0] — 2026-11-22

### Added

- **NIS2 evidence report — replaces the backup report.** The old PDF listed every backup event per VM over dozens of pages. The new report proves what NIS2 (Art. 21 (2) c) asks for: gap-free backups and logged restore tests. It is written for the IT lead, management and auditors.
  - **Two key figures, defined precisely.**
    - *Backup continuity* is the share of time every VM had a successful backup within its RPO. A gap only counts when more than RPO + 12 h lie between two backups (schedule drift is no gap); then the whole time beyond the RPO counts. VMs without a backup job are measured too, as daily, from when they were first seen. Pruned backups still count.
    - *Restore evidence* is the share of VMs requiring tests with a passed test within their cadence.
  - **No rounding up.** Percentages are whole numbers, truncated: "100 %" only when nothing was missed. Colours follow the printed number.
  - **Structure.** An overview page with the verdict in plain words, both figures as rings with their target, 12-month trends and a cluster table with traffic lights, plus sign-off lines for IT lead and management. Then one page per cluster with a daily strip, the gaps beyond RPO, the test status, the tests due and the period's tests. The appendix holds all gaps, the complete restore test log (failed attempts included, with the reason), the backup calendar per VM and day, and the method.
  - **Files.** Each report is written as one overall PDF, one PDF per cluster and a JSON file with every computed value.
  - **Rendering.** The report is built as HTML/CSS and printed with WeasyPrint. Charts are inline SVG. It uses the theme colours and the header wordmark. The brand font comes from the new `BSENTINEL_BRAND_FONT_URL`; without it, the image's Inter is used.
- **/reports shows the month so far.** Each cluster row now shows continuity, restore evidence, gaps, untested VMs and the verdict, in the same grid as the totals. **Preview** opens the report in the browser (overall or per cluster). **Create interim report** archives the current state. The archive offers the overall PDF, each cluster's PDF and the JSON.

### Fixed

- **A manual report no longer suppresses the month's automatic report.** The monthly run skipped any month that already had a report, including a snapshot made by hand mid-month. Now only an earlier automatic report counts.

### Removed

- The per-event backup report (ReportLab) and its drill-down on /reports, along with ReportLab and svglib. Archived old reports stay downloadable.

## [v3.18.2] — 2026-11-22

### Changed

- **A running restore on /restore takes less height.** Its details stood in one tall stack beside the ring while most of the card's width stayed empty. They now sit in columns under the VM name: progress (phase, data read, finish time) next to size and disks, plus a third column with IP, green checks and the time window while the restore is being probed. The card is now no taller than its ring. On phones the columns stack again.

## [v3.18.1] — 2026-11-22

### Fixed

- **The reports page tiles now sit in one grid.** The totals at the top and the counts of each cluster used different gaps (12 vs 8 px), so the cluster columns sat up to 16 px to the right of the tiles above them. Only the last column lined up. A VM's pills sat 4 px further right still. Every row now uses the same gap and right edge, so all columns line up at any width.

## [v3.18.0] — 2026-11-19

### Changed

- **A running backup's pipe in the diagram now shows travelling chevrons.** The soft light streak was barely visible on the light-blue pipe. Chevrons (›) now run through it, cut out in the panel colour, round corners and on into the arrowhead. That reads clearly in dark and light mode and differs from a replication's moving blocks, which keep their streak. The chevrons keep time with the clock, so a refresh or reload does not restart them. They stay still with reduced motion.

## [v3.17.6] — 2026-11-19

### Changed

- **Running backup tiles start at the top.** The tiles of a row share one height but not their content: some have a "slow" line, and the disk bars differ. Centred vertically, the names and the rings sat at different heights. Ring and text now start at the top edge.

## [v3.17.5] — 2026-11-19

### Fixed

- **The disk bar of a running backup appeared only after the page had been open for a while.** Only the live poll (every 30 seconds) built the bar. The tiles the server delivers on page load had none. The server-rendered tile now carries the same disk bar.

## [v3.17.4] — 2026-11-19

### Fixed

- **The overview showed running backups only after a reload.** The overview reads running backups from a short-lived cache and never waited for PVE. When nobody had looked for a few minutes, the cache was stale. The page then showed only the sync's in-progress markers, which expire after 6 hours, so long backups were missing. The refresh it started filled the cache only for the next load, and the overview has no live poll. With nothing recent cached, the overview now fetches all clusters live in parallel and waits up to 4 seconds. A slow or unreachable cluster still falls back as before.

## [v3.17.3] — 2026-11-18

### Fixed

- **"Restore due" counted tests that were not due yet.** The tile, its filter, the dashboard, the weekly report and the metrics also counted the heads-up before the due date (from 14 days ahead; on a monthly cadence that starts 16 days after a passed test). Seen live: fw-central and srv01-berlin, tested successfully on 1 and 2 November, showed as "2 restore due". Only overdue and never-tested VMs count now; the heads-up stays on the VM as "due in N d".

## [v3.17.2] — 2026-11-16

### Fixed

- **A backup still being synced counted as a copy and was offered for a restore test.** PBS writes a snapshot's manifest last; until then the snapshot already exists but has no size, and PVE lists it with size 1. Seen live: a pull sync of VM 142 had just created its first snapshot on the offsite datastore. The cluster page showed "PBS ×2", and the restore host listed the half-synced snapshot as a restore source. Unfinished PBS snapshots (no size from PBS, size ≤ 1 from PVE) now count as no copy, and the restore picks only finished snapshots. A manual test waits with a clear message ("no finished backup yet, e.g. the sync is still running") until the next sync after the copy is complete.

## [v3.17.1] — 2026-11-16

### Removed

- **One-off migration 11 removed again** after it was applied.

## [v3.17.0] — 2026-11-16

### Fixed

- **"Booting" is "–" when no check turned green.** It used to read "0 s", which looked like a measured value. Now it says that the boot time is unknown; the whole wait after the start counts as the reachability check. Existing runs are converted.
- **The resumed run of 16.11. showed "Booting 1 s".** v3.16.0 restored its breakdown from the start of the probe window, not from the first green check, which was never recorded for it. Its booting is now "–" and the 11:43 after the start count as the reachability check.

## [v3.16.1] — 2026-11-16

### Removed

- **One-off migration 10 removed again.** It restored the phase breakdown of a single run and has done so; the version number stays reserved.

## [v3.16.0] — 2026-11-16

### Fixed

- **Runs resumed after a deploy had no phase breakdown on the duration.** The timings were kept only in the worker's memory, so a run resumed after an app restart recorded none, and hovering its duration showed nothing. Every phase change is now stored with its time (`phase_marks`), also by the resume, and the timings are computed from it at the end. The restart's downtime counts towards the phase in progress (the restore keeps running on the host). Migration 10 restores the breakdown of the 6.5 TB run of 16.11. that two deploys resumed, from the restore host's PVE task list.

## [v3.15.0] — 2026-11-16

### Added

- **Running-backup tiles show a disk bar.** Like the running-restore card: one segment per disk (width by size, colour by storage), filled up to what the backup has sent of it; the disk in progress pulses at its edge. PVE backs up a VM's disks one after another in the order of its log (`include disk …`), so the overall percentage maps onto the disks in that order. Each disk weighs what it contributes to the run: its dirty data in an incremental run, its whole size when its bitmap was unusable, nothing when it is clean. EFI vars and TPM state are left out, as in the size column.

## [v3.14.0] — 2026-11-16

### Added

- **The disk bar of a running restore shows its progress.** Each disk fills with the share already copied; the part still to come is dimmed, and the disk being restored pulses at its edge. With several disks you see which one is being restored. The worker records the per-disk percent from pbs-restore (`disk_progress`, also kept across a resume after a deploy); a single disk without it follows the run's percent, and after the copy every disk is full. The bar updates live with the progress poll.

### Changed

- **Restore ETA is a point in time.** The running-restore card showed a duration ("ETA ~5 h 37 min"), the backup tiles a time ("until 10:41"). The restore card now says "until 16:20" too (with the date when it is not today), set like the card's other lines instead of bold.



### Fixed

- **Weekly report still showed a datastore twice.** The connections of the same PBS in different clusters can carry different (or no) certificate fingerprints, so v3.13.0 still kept two of three. A datastore now counts as the same if the PBS has the same name *or* the same fingerprint.

## [v3.13.0] — 2026-11-16

### Changed

- **Expected finish of running backups no longer trusts the average of the whole run.** A full read (dirty bitmap invalid or new) walks every disk end to end; unallocated space passes at several GiB/s with `write: 0 B/s`, real data at the storage's speed. Extrapolating the run's average mixed both, and the ETA drifted with every empty stretch (seen on a 3.1 TiB VM on qcow2, all bitmaps invalid). The ETA now projects the remaining real data at the current data rate — the time-weighted median throughput of the last 30 minutes, which empty stretches barely move — and the remaining empty space at the empty-space rate.
- **Allocated disk size sharpens the estimate.** For a full read the disks named in the log (`include disk …`) are looked up once per VM via PVE's volume info; on file-based storages (qcow2/raw on directory, NFS, CIFS) its `used` is the allocated size, so the data still to come is allocated minus data read so far — wherever the empty space sits, typically at the end of a disk. PVE only answers with `VM.Config.Disk` (or `Datastore.Allocate`); the bootstrap does not grant it. Without it, or on storages that report nothing, the rest is assumed to have the mix of data and empty space seen so far.
- **Progress positions above 1 TiB come from the percentage.** vzdump rounds "1.0 TiB" to one decimal, coarser than one percent of a few TiB; where that is the case the logged percentage is the position.

### Fixed

- **Weekly report listed the same datastore once per cluster.** A PBS attached to several clusters has one connection — and one usage row — per cluster, so a filling datastore appeared up to three times under *Datastores*. It is now listed once (same PBS = same certificate fingerprint, else the same name).

## [v3.12.2] — 2026-11-15

### Fixed

- **A finished restore test was overwritten as "stuck".** The worker tears down the restored VM and its helper first and records the result right after. If the stuck-run watchdog checked in exactly those seconds, it saw a 'running' run with an empty host and marked it "error: recovered: run was stuck 'running'". That overwrote the real result (e.g. *limited*) and unlinked its restore test, which then looked manually documented. The watchdog now re-reads the run and only writes while it is still 'running'. Migration 9 restores the result of runs that were already overwritten this way (their probe checks stay lost).
- **A deploy before the restore began ended the run as an error.** A run interrupted during pre-flight or helper start has nothing on the host to resume. It used to wait for a VM that never came and was then ended by the watchdog. Now its half-built helper is removed and the run goes back into the queue at its place.

## [v3.12.1] — 2026-11-15

### Changed

- **"Show log" links always show the pointer.** `.restore-log-link` sets `cursor: pointer` itself, so it no longer depends on where the link sits (VM details, cluster restore tests).

## [v3.12.0] — 2026-11-15

### Added

- **Custom probe timeout marked in the VM list.** A VM with its own timeout shows a stopwatch with "+" at the right end of the restore column; hovering it shows the minutes ("Custom timeout: 12 min"). VMs on the global default keep an empty slot, so the symbols stay aligned.

### Changed

- **Restored VMs lose CPU and RAM affinity before they start.** The restore host's CPU differs from production, so cores pinned with `affinity` and memory bound to host NUMA nodes with `numaN` (`hostnodes=…`) may not exist there and could stop the VM from starting. Both are removed together with PCI passthrough (as root); `numa: 1` (NUMA emulation without host binding) stays.

## [v3.11.4] — 2026-11-15

### Fixed

- **Per-VM probe timeout was saved but never shown — and then lost.** The cluster page did not read `probe_window_seconds`, so the *Timeout (Min.)* field always came back empty with the grey default. Because the restore settings save every field on each change, the next change to any other field sent the empty timeout and reset it to the global default. The saved value is now shown again and kept.

## [v3.11.3] — 2026-11-15

### Fixed

- **Text cursor over links and buttons in the VM details.** "Show log" and the other links and buttons in an expanded VM showed the text cursor instead of the pointer: the cursor reset used `:is(…, .vm-history-bars)`, whose class raised its specificity above the pointer rule. It now uses `:where()`.

## [v3.11.2] — 2026-11-15

### Fixed

- **Restore dot stayed grey after a documented test.** The dot in the restore column only reflected the last automated run, so a cancelled run kept it grey even after a successful test was documented by hand. It now shows the newer of the last run and the last valid test (passed/limited, automated or manual); cancelled and held runs say nothing about the backup and are skipped.

## [v3.11.1] — 2026-11-15

### Fixed

- **First restore test in the VM details was hidden.** The table header in the details inherited the VM table's sticky offset under the top bar and covered the newest entry. Tables inside the details no longer stick.

## [v3.11.0] — 2026-11-15

### Added

- **Countdown for the reachability window.** While a restored guest boots and its reachability is checked, the live restore card (on `/restore` and the dashboard) shows "Probe window: 3:42 left" with a bar of the time already used — the first delay plus the timeout, i.e. until the test gives up. It ticks every second between the 3-second polls.
- **Restore tests in the VM details.** Expanding a VM on the cluster page now shows a *Restore tests* section with its latest 10 tests: automated runs with every outcome (also cancelled and error) with trigger, start, end, duration (phase breakdown on hover), status, checks and log, plus manually documented tests.

### Fixed

- **Restore-test tooltip mixed up two dates and showed raw status names.** It paired the last run's result with the date of the last valid test (e.g. "Last result: cancelled (03.11.2026)" while the cancelled run was later) and showed "cancelled" untranslated. It now lists the last run's result with its own date and, separately, the last valid test (passed, limited or documented) — the one that governs the due date. Cancelled and held results are translated.

## [v3.10.5] — 2026-11-15

### Changed

- **Restore phase "Booting" ends at the first green check.** It used to cover only the start command (always ~0 s), and the whole boot was counted as "Reachability check". Booting now runs from the start command until the first check answers (ICMP, ARP or a port); from there on it is the reachability check. The live card shows "Booting" until then. If no check turns green, booting shows 0 s and the whole wait counts as the reachability check — we don't know how fast the guest booted, not that it didn't. Waiting for the restore's config lock before the start now counts as "Network adjustment".

## [v3.10.4] — 2026-11-15

### Changed

- **Stale-copy note wraps as a whole.** In the protection tooltip, "(older than 9 days – stale, check the sync)" no longer breaks inside the parentheses; if it doesn't fit, it moves to the next line as a unit.

## [v3.10.3] — 2026-11-15

### Fixed

- **Wrapped list items in tooltips keep their indent.** A long "• …" line (e.g. a stale copy in the protection tooltip) wrapped back to the tooltip's left edge. Tooltip lines starting with "•" are now rendered as list items with a hanging indent, so the continuation lines up under the item's text — in every tooltip.

## [v3.10.2] — 2026-11-15

### Fixed

- **Protection pill counts every server that holds a copy.** A second copy older than its window (7 days, 9 with a weekly sync job) used to drop out of the count, so a guest stored on two PBS showed **PBS ×1** while the tooltip listed both. It now shows **×2**; the stale copy is marked "stale, check the sync" in the tooltip and turns the pill yellow (warning) until both servers are current again — a second copy whose sync stopped only protects the past. A guest on a single server stays blue ("single").
- **Size column shows the sum of all volumes.** When a sync could not read a guest's `qm config`, the size fell back to PVE's `maxdisk` — only the boot disk — and overwrote the stored total (e.g. **100 GB ·10** for a VM with 6.9 TB on ten disks, while the tooltip listed all ten). The size now stays the sum of the known volumes.

## [v3.10.1] — 2026-11-11

### Changed

- **The LXC sandbox config rewrite now drops `gw=`.** A restored container kept its original default gateway, which points at a host that does not exist in the isolated sandbox — dead weight (reachability is on-link, via a helper host pinned in the container's own subnet). The gateway is now stripped along with the bridge/tag/firewall. The two remaining review nits from the LXC feature are now closed.

## [v3.10.0] — 2026-11-11

Milestone release consolidating **LXC container restore testing** — built, reviewed and verified end-to-end on the live restore host (a Corosync Qdevice restored, booted and answered on TCP 5403). The feature and its on-host fixes shipped incrementally in v3.9.26–v3.9.30; this release adds the remaining UI polish and documentation and marks the feature complete.

### Added

- **Target-storage capability badges.** The storage list under *Settings → Restore server* now marks each storage **VM** (image-capable, `content=images`) and/or **CT** (container-capable, `content=rootdir`), so it is obvious which guest kind a storage can hold — container-only storages are now selectable and labelled as such.
- **Documentation.** README, the admin and user guides (de/en) now describe container restore testing: `pct restore` onto a `rootdir` storage, config-based IP discovery (no guest agent), the per-guest storage capability, and setting a container's service port (e.g. 5403 for a Qdevice).

### Summary of the LXC feature (shipped v3.9.26–v3.10.0)

- Restore tests cover **LXC containers** alongside QEMU VMs, reusing the whole probe/queue/UI pipeline; guest-type dispatch runs `pct restore`/`pct start`, rewrites the container config for the sandbox (netN repoint, bind-mounts dropped, `hostname` rename) via PUT, discovers the IP from the `netN` config, and gates target storages by `rootdir` capability. Per-disk distribution across storages stays VM-only.

## [v3.9.30] — 2026-11-11

### Changed

- **The live host graphs on /restore (RAM, storage, disk, network) no longer start empty on every reload or page change.** Each graph's rolling ~5-minute buffer and its last rendered state are kept in the browser's `localStorage` and restored immediately on load, so the accumulated curve is there at once and keeps running instead of rebuilding from scratch. A snapshot older than the graph's own 5-minute window is dropped (no stale curves), and every storage access is guarded so a private window or blocked storage simply falls back to the old rebuild-live behavior.

## [v3.9.29] — 2026-11-11

### Fixed

- **LXC sandbox config rewrite failed with HTTP 501 ("Method 'POST …/lxc/{id}/config' not implemented"), so the restored container kept no NIC.** The container config update was sent as POST; PVE only implements **PUT** for `/nodes/{node}/lxc/{vmid}/config` (POST is fine for QEMU, which is why the VM path worked). Added a `put` to the restore API client (HTTP PUT / `pvesh set`) and use it for the LXC net/bind-mount/hostname rewrite. Found on the second on-host Qdevice run — the restore and boot now succeed (qnetd answered on 5403), only the NIC repoint was failing.

## [v3.9.28] — 2026-11-11

### Fixed

- **LXC restore from PBS failed with "content type needs to be 'vztmpl'".** The container restore invoked `pvesh create …/lxc -ostemplate <backup>` without `-restore 1`, so PVE treated the PBS backup volume as a container *template* instead of a backup. Added `-restore 1` (restore from backup) and `-force 1` (overwrite the reused restore vmid, as `qmrestore` does). Found on the first on-host Qdevice run.

## [v3.9.27] — 2026-11-11

### Fixed

- **Two restore-loop tests still asserted the old "containers are refused" behavior** and failed CI for v3.9.26 (they are database-gated, so they did not run in the pre-merge local suite). Updated to the v3.9.26 behavior: `build_plan` refuses only an *unsupported* guest type (not qemu/lxc), and a due container is now enqueued like a VM. No production code change.

## [v3.9.26] — 2026-11-11

### Added

- **Restore tests now cover LXC containers, not just VMs.** A container is restored from PBS into the isolated sandbox (`pct restore`), booted and probed exactly like a VM — liveness (ICMP/ARP) plus the configured TCP ports accepting a socket connection — and classified passed/limited/failed with the same queue, scheduling, live card, phase timings and teardown. The first case is a Corosync **Qdevice** LXC (set its probe port to 5403). The whole QEMU/VM path is unchanged.
- **Container-specific pieces.** IP discovery without a guest agent (a container's static `ip=` is read from its `netN` config each probe pass, so the helper reaches it in its real subnet; `dhcp` falls back to the sandbox DHCP). A container-aware sandbox config rewrite (netN repointed to the sandbox bridge/VLAN keeping `hwaddr`/`ip`, host bind-mounts dropped, renamed via `hostname`). Target-storage selection now distinguishes `rootdir` (container) from `images` (VM) capability, and the Settings storage list surfaces container-capable storages so they can be picked.

### Note

- The container restore path (`pct restore` flags, task-log progress) wants one confirming run against the live restore host (the Qdevice, port 5403) before it is relied on; per-disk distribution across storages stays VM-only for now.

### Fixed

- **A running backup no longer drags the encryption percentage down (e.g. "99 % encrypted").** A backup in flight has no manifest yet, so its encryption state is unknown (stored as NULL — "not known yet", not "unencrypted"). The encryption audit counted these in the denominator but never as encrypted, so every in-progress backup lowered the figure. Both audit queries (dashboard tile and governance) now exclude encryption-unknown backups from the tally, consistent with the unencrypted-VM notification, which already did. The fix is source-agnostic (PBS and PVE).

## [v3.9.24] — 2026-11-10

### Added

- **A finished restore test now records where its time went.** Each run stores the wall-clock seconds spent in every pipeline phase (setup, checking backup, helper container, restoring, adjusting network, booting, checking reachability) in a new `phase_timings` column. The *Dauer* column on /restore shows the breakdown on hover (dotted underline), and the restore/data-copy phase carries its effective throughput (bytes copied ÷ its seconds) — so a slow test can be pinned to the phase that caused it, and the copy rate compared against the storage's benchmark. Runs resumed after an app restart record no breakdown (they missed the copy phase) and simply omit the tooltip.

## [v3.9.23] — 2026-11-10

### Added

- **A guest too big for its preferred restore target now falls back to the next ticked storage that has room**, instead of only ever trying the first one. Selection is a pure, unit-tested helper (`choose_target_storage`); the drainer's live fit check and the benchmark interlock follow the chosen storage automatically. A guest larger than *every* single target storage used to sit queued and retry forever — it is now dequeued with an actionable error.
- **When no single storage can hold the whole guest, its disks are bin-packed across several storages** and restored disk by disk (first-fit-decreasing over `vm_disks`, pure and unit-tested). `_restore_distributed` allocates a volume per disk on its planned storage, restores each image with `pbs-restore`, then assembles the config with the disks repointed at the new volumes, rolling back on failure. This path only engages for guests that would otherwise have errored, so it cannot regress a normal single-storage restore.

### Changed

- **The cluster prefix in a running-restore card's title is now muted.** `cluster:vm` shows the cluster name and colon in grey with the VM name in bold (on both /restore and the dashboard card), matching how the VM-cluster pairing already reads on the dashboard's recovery-evidence table.

## [v3.9.22] — 2026-11-06

### Added

- **Per-volume sizes are now shown wherever they matter for a restore.** Each guest's provisioned size and its per-disk breakdown appear on the cluster page (a sortable *Größe* column, plus a *Volumes* section with a segmented bar in the expanded VM detail), on the dashboard (the running-restore card and the recovery-evidence table), and on /restore (the running card gets the size, a segmented bar and a storage legend; the runs table and queue get a *Größe* column). The bar draws one segment per disk, width proportional to its size and coloured by storage.
- **Data behind it.** The PVE sync now reads each guest's `qm config` / `pct config` (in parallel) and stores the per-disk `{dev, storage, size_bytes}` in a new `vm_disks` table, plus a `disk_bytes` total from `maxdisk`. A config fetch that fails leaves the previously known breakdown intact rather than wiping it.

## [v3.9.21] — 2026-11-06

### Added

- **The write-performance test now covers every restore target storage, not just file-based ones.** It allocates a throwaway volume on the storage via `pvesm alloc` and runs fio against its real device path, so block storages (lvmthin, zfs) work alongside dir/nfs — the test hits the exact path a restore writes its disks to. The volume is always freed afterwards, and volumes leaked by a crashed run are swept before each test.
- **Live progress while the test runs.** The storage row shows a progress bar, a throughput **sparkline** (so you can see whether the rate fluctuates), the current write rate and ETA, and a **Cancel** button that stops fio and frees the scratch volume. fio's ETA stream is parsed on the host and mirrored through `app_settings`, so every worker sees it and a reload loses nothing.
- **A queued restore waits while its target storage is being performance-tested** — the mirror of the existing rule that a test won't start on a storage a running restore uses — so the two never fight the same disk for I/O (which would also skew the measurement). Runs targeting other storages are unaffected.

### Changed

- **Restore target-storage table.** The measured rate now shows as a **value** (or *unbekannt*) with a small **test icon** directly before it (hover shows when it was last measured); the running test moves to its **own full-width row below** the storage instead of being squeezed into the Performance column. The redundant **PVE-type column** is gone — the storage icon's hover already shows the type.

### Fixed

- Restore storage-table layout: the **Disk-type dropdown** no longer clips its label, the header is no longer shaded, and the table is content-width, so the header band and row rules no longer stretch across the card.

## [v3.9.20] — 2026-11-06

### Added

- **Write-performance test for local restore storages (Settings → Restore).** Each file-based local target storage gets a *Test* button that runs fio on the restore host in the background (~5 min): random write, O_DIRECT (cache bypassed), 4 MiB blocks (≈ PBS chunk), time-based — writing a real image file on the storage, which is then removed. The measured sustained write rate becomes that storage's **100 % (`disk_max`) on the Disk-I/O graph** instead of the disk-class estimate.
  - **fio only.** If fio isn't installed, the button is replaced by a hint with an *install fio* action (over the existing root SSH).
  - The button is **inactive only for a storage that a running restore is writing to** (its target storages); the last result and timestamp show on hover.

## [v3.9.19] — 2026-11-06

### Changed

- **Restore-host graphs: the value line sits below the box instead of over the sparkline.** Each graph is now a cell of the box plus a caption row beneath it, so the `↓ … · ↑ …` figures no longer overlap the curve. The graph box itself matches a KPI tile's height and the value line adds one row below it (the KPI tiles are unchanged).

## [v3.9.18] — 2026-11-06

### Changed

- **Restore-host graphs are easier to read.** The sparklines now draw with a visible accent line and a soft fill instead of the near-invisible border/panel tones. The **Disk I/O** box is renamed (dropped "local"), and its **utilization %** is now plotted as its own line on a fixed 0–100 % scale (distinct blue) in addition to the headline figure.

## [v3.9.17] — 2026-11-06

### Changed

- **The reachability check now really runs every ~5 s and never waits on long timeouts.** A probe pass could stall for many seconds before it even tested anything: the per-pass guest-agent lookup used the default 60 s API timeout (a booting Docker-host agent is slow to answer), and the probe's HTTP budget still grew with the number of ports (left over from the old serial agent). Now:
  - the guest-agent/config read during probing uses a short **3 s** timeout, so a slow agent yields "no IP yet" for that pass instead of freezing the cadence;
  - once the agent has reported the guest's live IP it is **remembered** — a later timed-out lookup no longer drops the probe back to the DHCP-fallback IP;
  - the probe HTTP budget is small and **bounded** (the agent already tests every IP/port in parallel, each capped ~2 s), instead of scaling with the port count;
  - the loop paces from each pass's **start**, so the next check begins ~5 s later regardless of how long the pass took — two ports coming up are shown within one interval.

## [v3.9.16] — 2026-11-06

### Fixed

- **Disk/Network headline % showed "undefined %" / "NaN %".** The restore-progress payload sent only the raw rates, not the utilization fields the new headline reads, so the client had nothing to format. It now also sends `disk_util`, `net_in_pct` and `net_out_pct`.

### Changed

- **RAM utilization % moved into its box headline** (like disk and network); the RAM overlay is now just `used / total`.
- **The graph overlay uses a narrower font and stays on one line** (smaller size, tight tabular numerals, no wrap) so `↓ … · ↑ …` no longer wraps in the slim boxes.

## [v3.9.15] — 2026-11-06

### Changed

- **Cluster page: the manual-documentation form now uses the full width too.** Instead of a width-capped block, the form spans the section: the VM multi-select sits tall on the left, the four short fields (date, result, recovery type, duration) form a 2×2 beside it, and the note and save button run across the whole row below — so the space is used sensibly rather than leaving the right half empty.

## [v3.9.14] — 2026-11-06

### Changed

- **Cluster page: recent restore tests run full width, with the documentation form compact below.** The evidence table now spans the whole section (more room for the VM, start/end, runtime, status and check columns) instead of sharing a row with the manual-documentation form; that form moves underneath and is width-capped so it stays compact rather than stretching across the page.

## [v3.9.13] — 2026-11-06

### Changed

- **Restore-host graph boxes read more consistently.** The disk box now uses arrows like the network box — **↓ write, ↑ read** (instead of the "S"/"L" labels) — and its headline carries the real **disk utilization %** (busy time from the device's io_ticks), not a throughput-vs-max ratio. The network box likewise moves its **link-utilization %** into the headline. RAM and the storage boxes keep their name in the headline and now show **"used / total · %"** in the overlay (e.g. `20 GB / 500 GB · 4 %`) instead of "belegt …".

## [v3.9.12] — 2026-11-06

### Changed

- **Cluster page: the restore-tests panel now matches the dashboard and gets the room it needs.** The recent restore tests are shown as the same evidence table as the start page — VM, start, end, runtime, status and the per-check chips (a manually documented test still links its note) — instead of the old single-line list, and up to 10 are listed. The layout is rebalanced: the manual-documentation form is more compact and sits in a narrower left column so the table has the width on the right, and that box is retitled "Manuelle Restore-Tests dokumentieren".

## [v3.9.11] — 2026-11-06

### Fixed

- **A resumed restore no longer shows "finalizing" (Cache-Flush) while it is really checking reachability.** When a deploy restarted the app mid-run, the resume path went straight into the probe loop without advancing the phase, so the running card kept the stale "finalizing" the restore's last 100 % progress left behind — even with the IP detected and port checks already coming back green. Resume now sets the phase (network → booting → probing) exactly like a fresh run.

## [v3.9.10] — 2026-11-05

### Changed

- **Probing starts sooner and polls tighter.** The pre-boot wait before the first reachability probe drops from 30 s to 10 s, and the gap between probe passes from 30 s to 5 s — an early pass that fails (guest not up yet) is harmless and simply retried, so a ready guest is now caught in seconds instead of sitting through long fixed gaps. These knobs aren't in the settings form, so a value frozen into an earlier save no longer pins them: the config loader always applies the current default, and the faster timing takes effect immediately without re-saving settings.

## [v3.9.9] — 2026-11-05

### Changed

- **Reachability checks run concurrently — a probe pass no longer crawls.** The helper agent used to test each target's ICMP, ARP and every TCP port strictly one after another, so a closed/not-yet-listening port sat through its full 2 s timeout before the next was even tried — and a guest with several addresses (a Docker host reports its `172.17`/`172.20` bridge IPs alongside the real NIC) multiplied that. The checks now run in parallel, so a pass costs roughly a single timeout instead of the sum, and the second port comes back green right after the first rather than seconds later. (Only IPv4 on the guest's real NIC is ever probed — never IPv6, which the agent does not test.)

## [v3.9.8] — 2026-11-05

### Fixed

- **Readable "helper unreachable" diagnostics.** When the helper agent can't be reached on its management leg, the run log used to cram the helper's inside-container network state onto one line (`helper netdiag [addr: … || route: … || gw-ping: …]`, newlines flattened, raw `ip -o` backslashes and all). It now renders as clean sections — an `addresses` summary (iface + IP per leg), each route on its own line, and a one-word `gateway` verdict (`answers (… ms)` / `no answer`) — the same style as the sandbox diagnostics.

## [v3.9.7] — 2026-11-05

### Added

- **Backup pre-flight before a restore test.** Before a helper is provisioned and a (minutes-long, many-GB) restore is kicked, the run now reads just the backup's config via PVE's own `vzdump extractconfig` — which uses the storage's configured PBS key. A wrong key, missing permission, cert mismatch or unreachable PBS now fails in ~1 s with the real reason and **no helper churn**, instead of the old pattern where a helper container flashed up, the restore died at config extraction, and every retry repeated it. Only a *recognised-fatal* error aborts the run; an inconclusive one (e.g. the endpoint absent on an older PVE) falls through to the normal restore, so a backup that would restore is never falsely blocked. New "Checking backup" phase.

## [v3.9.6] — 2026-11-05

### Fixed

- **A restore that fails before a VM exists now shows the real reason, not misleading network diagnostics.** When a restore aborts at the start — a wrong PBS encryption key, missing permission, or an unreachable PBS server — no guest is ever created, yet the run log led with a sandbox network diagnosis ("guest unreachable / no NIC configured") of a VM that never booted. The run log now **leads with the actual cause** (e.g. *"backup decryption failed — the PBS encryption key on the restore host does not match this backup's key"*) and only appends sandbox/helper diagnostics when a VM was actually restored and started. The wrong-key message is also produced when the restore dies before its PVE task even registers, not just when the task runs and fails.

## [v3.9.5] — 2026-11-05

### Fixed

- Follow-up to v3.9.4 (whose pipeline failed only on now-updated unit tests, so it never deployed): the fail-closed probe refusal drops malformed ports exactly like the normal probe path, and the in-helper agent tests now cover the /32 sandbox source, the ARP/RPF hardening and the route-via-sandbox refusal. No change to restore behaviour beyond that refusal-port cleanup.

## [v3.9.4] — 2026-11-05

### Changed

- **The helper's management leg can share the restore guests' subnet, so the app reaches the agent directly (no flaky routed path).** When the configured management IP range is in the same subnet as a restore guest, the isolated sandbox leg is pinned to a **/32** (instead of a second connected /24 on the helper, which made the management leg ambiguous/unreachable). The guest is reached by an explicit **/32 host route** on the sandbox leg, so longest-prefix match sends only the guest's traffic out the isolated leg and everything else (including the app) via the management leg. Per-interface ARP/RPF hardening (`arp_ignore`/`arp_announce`/`rp_filter`) stops the two legs from answering for each other. This is what lets guests that live in the management/host LAN be restore-tested at all.

### Safety

- **The probe now fails closed when the guest route is not via the isolated sandbox leg.** A restored guest keeps the production VM's IP *and* MAC, and the management leg may now share that subnet — so before probing, the in-helper agent verifies the kernel routes the guest out the sandbox leg. If it would go out the management leg, the agent refuses and reports the target as unreachable with the reason, so a missing/mis-ordered host route can never make a restore test reach (or disturb) the real production VM.

## [v3.9.3] — 2026-11-05

### Fixed

- **The restore queue can no longer stay "busy" while nothing is really running.** A run left in `running` by a crash, or one whose cheap helper container simply lingered on the host, kept the single-slot queue blocked forever: the stuck-run self-heal treated a still-present **helper** as proof the run was alive, so it never finalized the phantom — and because the run stayed owned, the reaper could not sweep the leftover helper either (a deadlock). Liveness is now the restore **VM** still on the host (restore/boot/probe) or a running PVE restore task; a lingering helper no longer counts. The wedged-run grace is also shortened (600 s → 180 s), still comfortably above the ≤60 s helper-provision window, so a genuinely progressing run is never mistaken for stuck.

### Added

- **Periodic orphan sweep.** Guests on the restore host that no live run owns are now destroyed on the short (~45 s) watchdog cadence, independent of a new run starting — previously cleanup only happened at the next run's start, so a crashed or wedged run could leave a helper (and its management IP/MAC) lingering indefinitely when the queue was idle. The sweep runs only while nothing is executing and verifies host identity first, so it never races a live restore or touches a production host.

## [v3.9.2] — 2026-11-04

### Fixed

- **Dashboard (`/`): the running-restore display now really shares the KPI tiles' row.** v3.9.1 placed it in grid column 1 but, because the tiles come first in the DOM and sit in column 2, grid auto-placement still pushed the running card onto a second row. Both are now pinned to grid row 1, so the running restore sits to the left of the tiles and the card stays as short as a cluster row.

## [v3.9.1] — 2026-11-04

### Changed

- **`/restore` graph boxes are all one size.** Disk I/O and Network no longer render wider than the RAM and volume boxes — every graph box now shares the same width (the dashboard KPI-tile size), so the row reads as uniform tiles with the queue still pinned left and the gap before the right-hand group.
- **Dashboard (`/`): the running-restore display moved up beside the KPI tiles.** It sat in a second row below the tiles and wasted vertical height; it now shares the tiles' row (running info left, tiles right) with a smaller progress ring and smaller type, so the card stays as short as a cluster row.

## [v3.9.0] — 2026-11-04

### Changed

- **Restore-host view redesigned as live 5-minute graphs.** On `/restore` the RAM, storage, disk-I/O and network **rings** are replaced by one row of boxes — Queue (pause/resume, no circle) pinned left, then RAM, each target volume, Disk I/O and Network, right-aligned — each a full-bleed line+area graph of the **last 5 minutes**, drawn tone-in-tone in the box's own palette (line = border tone, fill = panel tone) client-side from the poll. RAM and the volumes plot the **fill level** over time; Disk and Network the **throughput** against the disk ceiling / NIC link (line saturation at a glance). The storage- and disk-type icons sit in each heading. The poll now carries the raw host numbers (RAM/volume usage, disk/net rates, ceilings) and the client keeps the rolling buffer; the restore host snapshot stays a cached ~10 s read.
- **Dashboard (`/`): the restore-server card no longer shows the host resource rings** — those live on `/restore` now. It keeps the KPI tiles and the queue state (“N waiting”), so the card is as compact as a cluster row.

## [v3.8.6] — 2026-11-04

### Fixed

- **Restore queue no longer stalls with runs queued but nothing running.** The queue was driven only by the hourly auto-sync (plus a few event kicks), and the self-heal only finalized phantom 'running' runs — so once draining stopped (a missed kick, or a worker slot that finished but wasn't re-kicked) the queue could sit idle for up to an hour with runs waiting and nothing on the host. A short-cadence watchdog (~45 s) now kicks a drain whenever runs are queued, nothing is executing and the queue isn't paused; and the kick is no longer blocked by a finished-but-not-reset slot — only a genuinely 'running' restore holds it off. Pause and the single-slot guarantee are preserved, and a deploy/restart drains a stuck queue immediately.

## [v3.8.5] — 2026-11-04

### Fixed

- **Overall restore progress now actually works for multi-disk guests.** The two earlier attempts took the total from the PBS snapshot size (often absent) or from `qm config` (which may not carry `size=` mid-restore), so they silently fell back and a 5-plus-volume VM kept restarting at 0% for each disk. It now sums the bytes pbs-restore reports read across all disks (resetting per disk is handled) for the numerator, over the guest's total disk size read from the **storage content** for the denominator — both available throughout the restore, so the bar climbs 0→100 once across the whole guest and the ETA covers all of it. Still falls back to the per-disk percent if the total can't be read.

## [v3.8.4] — 2026-11-04

### Fixed

- **Overall restore progress now actually applies to multi-disk guests.** v3.8.3 weighed each disk against the *backup's* total size, but that figure is often absent for PBS backups — so it silently fell back to the per-disk percent and a 5-plus-volume VM still looked like it restarted at 0% for every disk. The total is now the **sum of the guest's own disk sizes** (from its config, which holds every volume once qmrestore has allocated them): self-contained, monotonic, and reaching exactly 100% when the last disk finishes.

## [v3.8.3] — 2026-11-04

### Changed

- **Restore progress spans all of a guest's volumes, not each one 0–100%.** A multi-disk VM showed every disk restart at 0% with an ETA from only that disk, so a big guest (e.g. 8 volumes) looked like it kept starting over. The running card now shows one overall percent and ETA, weighting each disk by its real virtual size (from the config) against the backup's total — monotonic, so the bar never jumps back. If a disk's size isn't known yet, it falls back to the per-disk percent (no regression).

## [v3.8.2] — 2026-11-04

### Changed

- **A failed restore test now records *why* the helper was unreachable.** When the probe can't reach the helper agent on its management IP, the run log held only `timed out`. It now captures a management-leg diagnosis over host SSH — is the agent listening **inside** the helper, does the **host** reach the mgmt IP (ping/ARP) and its agent port, did the mgmt leg get its address and routes — so the cause reads as agent-down vs L2/ARP vs IP-not-applied vs port-blocked. It is captured on the error path too (a probe that raised), which previously skipped the diagnosis.

## [v3.8.1] — 2026-11-03

### Fixed

- **Queue pause now holds across runs.** Pausing the queue while a restore was running still let the next queued VM start once that run finished — `drain` checked the pause only once, at entry, and `execute` blocks for the whole restore. It now re-checks the pause before every run, so a pause stops the queue before the next VM starts.

### Changed

- **Disk-I/O ring: the centre shows utilisation % and the write rate** — the two that matter — stacked like the network and RAM rings; the read/write line under the ring is gone. The hover tooltip still carries read, write and utilisation.

## [v3.8.0] — 2026-11-03

### Added

- **Live restore-run progress: detected IP and green checks.** While a restore test probes the guest, the running card now shows the detected / DHCP-assigned IP and the checks already green (ICMP/ARP and open TCP ports), refreshed on every poll — so a long probe window shows forward motion instead of a static card. The probe loop now persists each pass's checks for this.

## [v3.7.3] — 2026-11-03

### Fixed

- **Network ring centre: the ↓ / ↑ lines sit together, vertically centred.** They were pushed to the top and bottom of the ring; now they stack with normal line spacing as one centred pair.

## [v3.7.2] — 2026-11-03

### Changed

- **Restore host rings update live and read better.** The Disk-I/O and Network ring **tooltips** now refresh on the live poll (they were frozen at the page-load values). The **Network ring** shows the live throughput — ↓ in / ↑ out — in its centre, like the RAM ring, instead of a percentage of the link. Ring values no longer wrap mid-unit (`296 Mb/s` stays on one line). The host snapshot refreshes every ~10 s (was ~25 s) so the numbers move more often.

## [v3.7.1] — 2026-11-03

### Changed

- **Network ring reads in bits, like a link is rated.** The *In*, *Out* and *Link rate* values on the restore host's Network ring now show gigabit/megabit (`10 Gb/s`, `2,5 Gb/s`, `400 Mb/s`) instead of bytes — network transfer rates are measured in bits. A whole gigabit no longer carries a pointless decimal (`10 Gb/s`, not `10,0 Gb/s`); a fractional one keeps it (`2,5 Gb/s`). The disk ring stays in bytes.

## [v3.7.0] — 2026-11-03

### Added

- **Per-VM restore-test timeout.** A *Timeout (Min.)* field under *Primäre IP (Override)* in a VM's restore settings sets how long the test waits for the guest to come up before failing — the prober keeps re-probing every ~30 s across the whole window. Empty keeps the 5-minute default; raise it for slow-booting guests (e.g. ERP servers). The restore-test button now sits beside this field. A bogus guest IP (such as an application's internal `fake0` at `1.2.3.4`) is best handled as before, by pinning the real address in *Primäre IP (Override)* — the prober then uses only that IP and never waits on the dead one.

## [v3.6.4] — 2026-11-03

### Fixed

- **Restore host Network ring: the link rate is no longer multiply-counted.** Only physical NICs (those with a `/sys/class/net/<i>/device` link) count toward the link speed and the in/out throughput. Bonds, bridges, VLANs and container veth each echo the underlying link's speed and traffic, so a single 10GbE uplink read as ~50 Gbit/s (5,8 GB/s) across NIC, bridges and veths. The *Link rate* now shows gigabit the way a NIC is rated — `10,0 Gb/s` (one decimal), and whole `Mb/s` below 1 Gb/s.

## [v3.6.3] — 2026-11-03

### Changed

- **Reports: box headings sit in the top border line** — *Reports* (summary with totals and PDF button) and *Archive*, like on the other pages.

## [v3.6.2] — 2026-11-03

### Changed

- **Settings and notifications: box headings sit in the top border line**, like on `/restore`, the cluster page and the overview — *New cluster*, *NIST CSF 2.0 / NIS2 guardrails*, *Notifications*, *Colours and design*, *Recent settings changes* and the notifications list. Each box keeps one heading instead of a small label plus a title; on the notifications tab the first sub-box keeps the same gap to the heading as the sub-boxes keep to each other.

## [v3.6.1] — 2026-11-03

### Changed

- **Cluster page: the cadence label in the *Restore test* column has a fixed width.** *M*, *Q*, *HY* and *Y* take the same room, so the result dot and the run-state arrow after them line up in every row.

## [v3.6.0] — 2026-11-03

### Added

- **Cluster page: the *Restore test* column shows when a VM is queued or restoring.** A **circular arrow** at the right of the symbols stands still while the VM waits in the restore queue and **spins** while its restore runs; the hover adds *Queued* or *Restore running · N %*. Starting a test from the VM settings shows the queued arrow at once.

### Changed

- **The *auto restore* symbol is a clock** (like *scheduled* on `/restore`) — the circular arrow it used to be now means the live run state.

## [v3.5.8] — 2026-11-03

### Changed

- **Starting a restore test from a VM's settings keeps you on the page.** *Start restore test* in the VM settings panel on the cluster page queues the test in the background and confirms it (*Restore test queued*) — or says why it couldn't (no matching backup on the restore server, restore server unreachable) — instead of jumping to `/restore`. The panel stays open.

## [v3.5.7] — 2026-11-03

### Fixed

- **Past restore-test durations shortened by an app restart are corrected.** A one-time migration recomputes them from the run's start and end — and the duration of the documented restore test with them. Only runs that were provably never *held* are touched (*passed*, *limited*, *cancelled*, not promoted from a hold): a held environment's end time is set when it is later promoted or discarded, so its start–end span is not the restore's duration. *Failed* / *error* runs keep their stored duration.

## [v3.5.6] — 2026-11-02

### Fixed

- **Restore-test durations are correct across app restarts.** A deploy (app restart) during a running restore test resumes it — and the resume measured the duration from the moment it resumed, so the run showed only the tail after the restart: a 20-minute restore as `0:00`–`0:03`. The duration now runs from the run's recorded start. It also feeds the documented restore test's duration. Runs recorded before this fix are corrected in v3.5.7.

## [v3.5.5] — 2026-11-02

### Changed

- **`/restore`: a run and its *Show log* row read as one entry** — no divider line between them, the log row sits directly under its run.

## [v3.5.4] — 2026-11-02

### Fixed

- **Restore tests of VMs with jumbo frames start again.** A source NIC with `mtu=9000` kept its MTU on the sandbox bridge (MTU 1500), and Proxmox refused the start: *MTU '9000' is bigger than the bridge MTU '1500'*. Every NIC of the restored VM is now pinned to **MTU 1500** — VirtIO NICs get `mtu=1500`, other models drop their `mtu` and use the bridge's 1500.

## [v3.5.3] — 2026-11-02

### Changed

- **`/restore`: the run log is readable.** The network diagnosis captured when a test doesn't fully pass was one long line (`probe netdiag [… || …]`). It is now a short report, one fact per line: the **sandbox bridge** (state, attached NICs, their VLANs), the **restored VM's NIC**, the **helper's sandbox leg** (addresses, one route per line) and per **guest IP** ICMP (with round-trip time), ARP (MAC + state) and each TCP port as *open* / *no answer*. VLAN lists are compressed to ranges and limited to the sandbox bridge's own ports — the old capture was cut off after 40 lines and showed only the host uplink. Logs of earlier runs are re-rendered the same way.
- **The *Show log* row stays in the table's columns:** it starts in the VM column, and opening it no longer widens the table or shifts the columns.

## [v3.5.2] — 2026-11-02

### Changed

- **`/restore`: box headings sit in the top border line**, like on the cluster page and the overview — *Restore host*, *Held environments* and *Restore tests*. The *Reset* button of an active runs filter sits on the same line at the right.

## [v3.5.1] — 2026-11-02

### Fixed

- **Restore tests of Docker hosts no longer end in `error: timed out`.** The probe tested every IPv4 the guest agent reported — on a Docker host also a dozen `br-*` bridges, `docker0` and `wg0`, addresses that exist only inside the guest. The helper checks them one after another, so a single pass took over a minute while the app waited 15 s for it. Only addresses on the VM's **real NICs** (MAC listed in the VM config) are probed now; the IP the helper's DHCP handed out is probed **first**, the guest's other real IPs after it. The helper call's timeout grows with the number of targets, and a probe pass that fails (timeout, agent error) is retried on the next pass instead of ending the run — only a failure on the last pass counts.

## [v3.5.0] — 2026-11-02

### Changed

- **Overview: *Recovery evidence* is a table.** One row per restore test with **VM** (and cluster), **Start**, **End**, **Duration** (`h:mm`), **Status** and **Checks** — what the automated probe verified, as chips: ICMP, ARP and each TCP port, green if any of the guest's IPs passed it, red if none did. Start, end and checks come from the automated run behind the test; a manually documented test shows its date and *documented manually*.

## [v3.4.5] — 2026-11-02

### Fixed

- **Disk I/O ring is labelled *Disk I/O local* and scaled to local storages only.** It has always counted only the host's own physical disks (`/proc/diskstats`) — a restore onto an NFS target moves its data over the network and shows under *Network* — but its 100 % mark came from the fastest of *all* selected target storages, including network ones. A fast NFS target thus shrank the arcs of the local disks. The scale now comes from local storages only (NFS, CIFS, Ceph, iSCSI, PBS, … are skipped).

### Changed

- **The restore progress ring is as large as the RAM and storage rings**, on `/restore` and on the overview.

## [v3.4.4] — 2026-11-02

### Fixed

- **`/restore` no longer flashes "Host unreachable" right after an app start.** The page renders from an in-process snapshot of the restore host that is empty after every restart (e.g. a deploy) until the first background fetch finishes — and that empty state was shown as *unreachable*. It now shows *Loading restore host …* and reloads itself as soon as the fetch has an answer; *Host unreachable* appears only when the fetch actually failed.

## [v3.4.3] — 2026-11-02

### Changed

- **Cluster page: restore-test boxes reworked.** *Document restore test* and *Recent restore tests* are now the box headings, breaking the top border; the small sub-headings are gone. The form is two columns — the VM list on the left, test date, result, recovery type and duration stacked on the right in compact fields — with the note full width below and *Save restore test* bottom right; the box is about 40 % shorter.

## [v3.4.2] — 2026-11-02

### Changed

- **VM restore settings are more compact.** Two rows of four — Auto, Cadence, Retry, TCP ports / ICMP, Keep VM on failure, Primary IP, VLAN — with *Start restore test* right-aligned below; the dashed rule and extra spacing under the heading are gone. The read-only **Detected IP** field is removed.

## [v3.4.1] — 2026-11-02

### Fixed

- **Restore runs log: started runs sort by their *Start* column, newest first** (before: by finish time, so a long restore that finished late jumped above one started after it). Queued runs stay on top in queue order, then the running one.

## [v3.4.0] — 2026-11-02

### Changed

- **Overview: one *Restore tests* box, built like a cluster row.** The four separate KPI cards and the restore-server card are merged into one box whose heading breaks its top border. On top, right-aligned, six tiles exactly as wide as the cluster rows' tiles: **Queue** (new — restore tests waiting), **Coverage** (%), **Tested** (`ok/required`, split out of the old coverage card), **Due**, **Critical**, **This month**. Below on the left the running restore with the same ring and details as on `/restore` (VM, phase, data read, throughput, ETA — updated live), otherwise the queue state; on the right the restore server's RAM and storage rings. The whole box links to `/restore`.
- **Overview: *Recovery evidence* heading sits in the box's top border** too, like the other sections.
- **Linked text is never underlined on hover** (cluster names, the restore box).

### Fixed

- **Restore runs log order: queued, then running, then finished.** Queued runs come first in the order the drainer takes them (manual drag order, then FIFO — previously newest first), then the running restore, then finished runs newest first. Before, the running and finished runs were mixed by queue time.
- **`/restore` page title** reads "Restore tests | Backup Sentinel" like the other pages.

## [v3.3.2] — 2026-11-02

### Added

- **Live ETA while a restore is copying.** During the `Restoring` phase the running-restore card now shows a permanent **ETA** next to the ring, and the runs-table row shows it on hover — both update in place with the 3 s progress poll (no reload). The estimate is derived from elapsed × (100−%)/%, so it needs no throughput bookkeeping and shrinks on its own as the percent climbs; it is shown only during the data copy (the post-copy finalize/boot/probe have no meaningful byte estimate).

## [v3.3.1] — 2026-11-02

### Fixed

- **The restore helper is reachable on its management leg again (no more "/probe unreachable … No route to host").** The helper is dual-homed — a sandbox leg on the isolated bridge (to serve/probe the guest) and a management leg on the real interface (so the app reaches its agent). But the sandbox leg's DHCP fallback (used when no guest IP is known at provision) was addressed **from the management subnet** (`…/24` host .254), so the helper ended up with two interfaces in the *same* `/24` — one real, one isolated. That is textbook Linux ARP flux + ambiguous egress: the host's ARP for the management IP could be answered on the wrong leg, and the helper's replies could leave via the isolated sandbox leg (no uplink), so the management IP went intermittently unreachable. The sandbox leg's fallback now uses a dedicated, isolated range (`100.64.0.0/24`, RFC 6598 CGNAT — reserved, practically never on a LAN) that cannot overlap the management subnet, so the two legs stay cleanly separated and the management leg is always reachable. An operator override (`probe_primary_ip`) already pinned the sandbox leg to the guest's own subnet and was never affected.

## [v3.3.0] — 2026-11-02

### Fixed

- **A deploy no longer kills or interrupts a running restore test.** The restart-resume path was destructive: on every app restart it unconditionally destroyed the helper ("beim deploy wird immer der helper gekilled"), then ran `rewrite_nics` on the restored VM **before** waiting for the restore's config lock to clear — hitting "VM is locked (create)" — and that exception tore the restored VM down entirely. The next run then tried to *create* a VM 9000 that was still there. Resume is now non-destructive and lock-safe: it re-ensures the sandbox bridge, re-attaches to the still-running `qmrestore` task (re-discovering its UPID from the host if it was lost), and **waits for the config lock to clear before any config write or boot**. If the restore is still in progress it leaves the run `running` and tears nothing down. The existing environment is preserved — the helper is rebuilt **only when it is actually gone**, and the NICs/boot are redone **only when the VM is not already running** — so a deploy during a restore, or during its probe window, is a no-op instead of a teardown.

### Changed

- **Restore runs log: a *Start* column and compact `HH:mm` durations.** The queued-at column is replaced by the restore's **start time** (`dd.mm. HH:MM`); durations now read `h:mm` (e.g. `8:09` for a 489-minute restore), seconds truncated, never rounded. Cluster names are smaller/quieter (they are a hint), and the rows are a little shorter.
- **Drag-to-reorder the restore queue.** The not-yet-started (queued) runs carry a grip (⠿) on the left; drag one and the new order is persisted immediately (no "save"), via a new manual `sort_order` the drainer and the runs table both honour (falling back to FIFO for runs never reordered).

## [v3.2.8] — 2026-11-01

### Changed

- **Proper pagination for the restore runs log.** The pager was just a bare ‹ / › with no way to jump. It now shows first/previous, a windowed set of numbered pages (first, last and a window around the current page, with … for gaps), next/last, and a **"per page" selector** (25 / 50 / 100 / 200) that remembers the choice in a cookie across visits. The page size and all active column filters are preserved across every page and filter link.

## [v3.2.7] — 2026-11-01

### Fixed

- **Containers (LXC) are no longer sent through the VM-only restore and failing.** The restore pipeline is QEMU-only (`qmrestore`), so a `pbs-ct` backup failed deep in the restore ("unknown setting 'features'/'hostname'/'rootfs'", "got unexpected backup format 'pbs-ct'") and left a stuck shell behind. A due container is now skipped at enqueue, and any CT that still reaches the queue (e.g. a manual run) is refused up front by `build_plan` with a clear "containers (LXC) are not supported yet — VM restore only" instead of the confusing parse errors. Full LXC restore support is tracked as separate work.

## [v3.2.6] — 2026-11-01

### Changed

- **Dropped the (impossible) attempts to name the restore VM *during* the restore.** `qmrestore` holds a file lock on the VM config for the whole restore, and `qm set --skiplock` only skips the config *property* lock, not that file lock — so the earlier `-name`-on-create (v3.2.3, ignored by PVE) and `qm set --skiplock` (v3.2.5) just failed/timed out and wasted ~15 s per run. While a restore runs, PVE shows the still-nameless guest as its default "VM {vmid}"; the running sandbox is identifiable by its **helper**, which is named throughout. The restore VM is renamed to `<cluster>-<vm>` by `rewrite_nics` right after the restore, before it is started — so a guest that is held after a failure carries its real name.

## [v3.2.5] — 2026-11-01

### Fixed

- **The restored guest really is named during the restore now, not just after.** v3.2.3 passed `-name` to the archive-restore create, but PVE ignores a name override there — and the config is locked for the restore's whole duration, so the guest still sat as a bare "VM 9000" in the PVE UI the entire (often long) copy. The name is now set the moment the config exists via a root `qm set --name <cluster>-<vm> --skiplock` that bypasses the restore lock (name is pure metadata, never touches a disk), with a short retry; `rewrite_nics` still sets it after the restore as the durable guarantee.

## [v3.2.4] — 2026-11-01

### Fixed

- **Restore progress phase no longer sticks at "Finalizing volumes (cache flush)".** PBS logs `progress 100%` per disk, so a multi-disk guest reaches 100 on its first disk early; `_progress_fields` set the phase to `finalizing` at ≥100 but never reset it, so the card showed "Finalizing volumes (cache flush)" at e.g. 4% while later disks were still copying. The phase is now derived from the current percent on every update — "Restoring" below 100, "Finalizing" only at a true, sustained 100%.

## [v3.2.3] — 2026-11-01

### Fixed

- **A wedged restore queue now self-heals even while the single restore slot is occupied.** `recover_stuck_runs` lived only inside `run_restore_queue`, which is submitted to the one-slot restore executor — so a stuck or long-running resume/worker (e.g. a post-deploy resume probing an environment that was already gone) blocked the very recovery meant to unblock the queue, and the queue sat "running" with nothing on the host and nothing progressing. Recovery now also runs on each sync tick **off** that slot, and requests cancel on the stuck run so the doomed thread bails and frees the slot; then a kick lets the freed queue drain.
- **The restored guest is named at creation, not after.** The cluster+VM rename happened only once the restore finished, but the restore holds a config lock for its whole (often long) duration — so the guest showed as a bare "VM 9000" in the PVE UI the entire time. The name is now passed to the create-from-archive call, so the restored VM carries its `<cluster>-<vm>` name from the first moment.

## [v3.2.2] — 2026-11-01

### Added

- **Disk-I/O and Network rings in the host-capacity row.** Two dual-arc rings next to the RAM/storage rings on `/restore`: the outer arc is read / inbound, the inner arc is write / outbound. The fill is the share of a real denominator — the disk class's nominal throughput for disk, the NIC's negotiated link rate for network — the centre shows the headline percent (disk `%util`, the busier network direction), and the sub-line the live MB/s. Values come from one combined `/proc` read per ~25 s host refresh (no per-request or sub-second SSH), rates computed from the delta between samples, and the rings update live via the existing progress poll.

## [v3.2.1] — 2026-11-01

### Fixed

- **Creating the sandbox bridge no longer reloads the whole restore host's network.** `ensure_sandbox_bridge` applied the config host-wide (`pvesh set …/network` = `ifreload -a`), which bounces every interface — including vmbr0's production VLAN sub-interfaces (the management VLAN the helper's mgmt leg rides on). A single such reload could leave those stale until a reboot, surfacing as "restore helper agent /probe unreachable … No route to host" and PBS "client error (Connect)" on otherwise-healthy runs. The bridge is now only written to the config (`pvesh create`, still persistent + GUI-visible) and brought up at runtime with `ip link`, touching nothing else.

## [v3.2.0] — 2026-11-01

Milestone: automated restore testing is solid end to end. This release caps a
long run of hardening (v3.1.29–v3.1.67) — the isolated sandbox bridge, the
addressing/probe model (CIDR, real subnet size, optional VLAN, ARP liveness,
dropping the NIC firewall and pinning the probe source), live progress, cancel,
self-healing of a wedged queue, and the fixes so the restored guest is actually
reachable and verified.

### Added

- **The restore VM and its helper are now named after the cluster + VM, not just the reused vmids.** Instead of an anonymous `9000`/`9001`, the restored guest is renamed to `<cluster>-<vm>` (e.g. `prod-pbs-hamburg`) and its helper to `<cluster>-<vm>-helper`, so it is obvious at a glance in the PVE UI what each sandbox guest currently belongs to. Names are sanitised to valid hostnames and kept within the length limit.

## [v3.1.67] — 2026-11-01

### Fixed

- **Saved settings show up without a manual reload.** HTML pages were sent with `Cache-Control: no-cache`, which still let the browser's back/forward cache (bfcache) show a stale page — e.g. toggling a VM's Auto setting saved fine, but navigating away and back showed the old value until a hard reload. HTML is now sent `no-store`, so every navigation re-fetches and reflects the current state. (Static assets stay cached, busted by their `?v=`.)

## [v3.1.66] — 2026-11-01

### Changed

- **Restore log: the VM column now comes first, then the cluster** (header and rows, filters move with them).

## [v3.1.65] — 2026-11-01

### Fixed

- **A guest that answered ARP but not ICMP/TCP is now actually reachable (the probe no longer leaves from the wrong source address).** The helper's sandbox leg carries two subnets (its management-range address plus the guest-subnet address it adds), so the `/32` route to the guest had no fixed source and the kernel could send the probe FROM the management address. The guest then answered ARP (L2) but routed its IP reply to that wrong source via its own default gateway — which doesn't exist in the isolated sandbox — so the reply was lost and the guest looked "ARP-reachable but ICMP/TCP-dead". The host route now pins `src` to the helper's address in the guest's own subnet, so the guest replies straight back and ICMP/TCP work.

## [v3.1.64] — 2026-11-01

### Fixed

- **A restored guest with the Proxmox NIC firewall enabled is now actually reachable.** When the backed-up NIC had `firewall=1`, the restored VM hung off the Proxmox firewall bridge (fwbr/fwpr) on the sandbox, whose rules silently dropped the probe's ICMP and TCP — ARP still resolved, so the guest looked "reachable but dead" (a Proxmox Backup Server answering fine in production couldn't be probed in the sandbox). The sandbox is already isolated by its portless bridge, so `rewrite_nics` now strips `firewall=` from the restored NICs, attaching them straight to the sandbox bridge. Other NIC options (model, MAC, queues) are preserved.

## [v3.1.63] — 2026-11-01

### Fixed

- **The sandbox bridge is now created the PVE-native way, so it actually exists — persistent and visible in the GUI.** The previous approaches only ever appended an `interfaces.d` stanza or created the bridge at runtime, so it never appeared in the PVE GUI (Node → Network) and could silently be missing — without the isolated bridge, the helper and the restored VM have no segment to talk on and nothing can work. Now the bridge is created through `pvesh create /nodes/<node>/network` (VLAN-aware, portless/isolated, autostart) and applied, so it is written to the host config, shows in the GUI, and survives reboots. A runtime `ip link` pass still guarantees it is up immediately, and the run aborts with a clear error if the bridge cannot be brought up.

## [v3.1.62] — 2026-11-01

### Fixed

- **The isolated sandbox bridge is now created robustly and verified.** It used to write an ifupdown stanza and run `ifup` only when the config was absent — so a single failed `ifup` (or a reboot where `interfaces.d` isn't sourced) left the config present but the bridge **down**, and the guard then never retried: the restore ran on a bridge that didn't exist (and it never showed in the PVE GUI). The bridge is now created at **runtime** with `ip link` (idempotent, VLAN-aware, portless/isolated, brought up), a persistent stanza is still written best-effort, and a failure now aborts the run with a clear error instead of proceeding on a dead bridge.

### Added

- **The failure diagnosis now covers the host side too.** A non-passing run's log additionally shows the sandbox bridge's state and the NICs attached to it (the helper veth and the restored VM's tap must both be there), the restored VM's NIC `bridge`/`tag` (a VLAN mismatch means no L2), the per-port bridge VLANs, and an explicit TCP connect to each probed port — so an L2/VLAN problem is distinguishable from a guest firewall at a glance.

## [v3.1.61] — 2026-11-01

### Added

- **A failed/limited restore now records a network diagnosis from inside the helper** — so you can see *why* the guest was unreachable without any access to the helper container. Captured over host SSH (`pct exec`), it shows the sandbox leg's address and routes and, per guest IP, whether ARP resolves (a MAC in the neighbour table) and whether ICMP answers. `neigh … REACHABLE` with no ping ⇒ the guest is on the L2 but firewalls ICMP; `INCOMPLETE`/no entry ⇒ an L2/VLAN problem (helper and guest not actually on the same segment). It appears as the run's log.
- **The status hover now shows ARP** (✓/✗) next to ICMP and the ports, so a guest that is alive by ARP but firewalls ICMP is obvious at a glance.

## [v3.1.60] — 2026-11-01

### Fixed

- **Windows guests can now be verified even though they block ICMP.** A freshly restored Windows VM sits on an isolated sandbox with no gateway/internet, so Windows marks it an "unidentified" (public) network and its firewall drops inbound ICMP and most ports — the ICMP probe then failed although the VM was healthy. The helper now also does an **ARP** liveness check (ARP is answered below the firewall, so a live Windows guest always replies). ARP counts as "alive" in place of ICMP: a run passes when the guest is alive (ARP or ICMP) on any reported IP and the configured TCP ports are open; ICMP is no longer required for such guests. ("no internet" / "unidentified network" inside the restored guest is expected — the sandbox is deliberately isolated.)

## [v3.1.59] — 2026-11-01

### Changed

- **Probing now follows the guest at runtime instead of guessing one IP up front.** The helper always starts on the management LAN running DHCP (unless an override is set). Then, with no override, before every attempt the prober checks what the guest agent reports: while it reports nothing, it tries the DHCP-assigned management-range IP (a DHCP guest answers there); once the agent reports IPv4(s), it probes **every** reported address — the helper reaches each over the first free host it adds in that address's own subnet — and a check counts green if it passed on **any** of them, until the first attempt where every check is green. This fixes a static guest (whose IP the agent only reports after boot) being left probed on the management IP.
- **An operator override (CIDR, optionally with a VLAN) is now used rigidly.** When set, the helper is pinned to that subnet (first free host, dnsmasq hands the configured IP) and the prober uses exactly that IP, ignoring the guest agent.

## [v3.1.58] — 2026-11-01

### Fixed

- **A static guest whose IP the guest agent reports only after booting is now reached correctly (no longer stuck probing the management IP).** The prober checked once, too early, saw no agent IP, and fell back to the management-range address — so the helper never moved onto the guest's real subnet. Now, with no operator override, the probe **waits for the live guest-agent IP** (checking before every test) and targets that, so the helper adds the first host of the guest's own subnet. The management-range address is a guess (a static guest ignores our DHCP) and is only probed as a last resort at the end of the window, for a DHCP guest that has no agent to ask. A known/recorded IP is still probed right away.

## [v3.1.57] — 2026-11-01

### Fixed

- **The restore queue now un-wedges itself when a run is stuck.** One run left in status `running` blocks the whole single-slot queue — and a crash/kill mid-run, or a resume that failed before it could finalize, could leave a run `running` with nothing on the host, so the queue never advanced. On every queue pass the orchestrator now finalizes such a run automatically: past a grace period, with no running PVE task and neither its restore VM nor its helper present on the host, it is marked error and the queue proceeds. If the host is unreachable it does nothing (a transient outage is never mistaken for an empty host), and a real, still-running restore (VM/helper present or task running) is never touched.

## [v3.1.56] — 2026-11-01

### Fixed

- **The restore-host RAM ring now shows what is actually free.** It read PVE's node status, whose `free` counts reclaimable buffers/cache as *used* — so the ring showed far less free RAM than the host really had (and the RAM-fit check could wrongly reject a restore). It now reads `/proc/meminfo` over SSH and reports **MemAvailable** (reclaimable cache counted as free, matching `free`'s "available"); the ring fills by truly-used RAM, and both the ring and the RAM-fit check use the honest number.

### Added

- **RAM breakdown on hover.** Hovering the RAM ring shows used / buffers-cache / free / available, like `free -h`.

## [v3.1.55] — 2026-11-01

### Changed

- **A restored VM that kept its own static IP is now reached at that IP, honouring its subnet.** When the guest agent of the restored VM reports an address (e.g. `10.71.202.20/24`) — a VM that never took our DHCP because it is statically configured — the probe now targets **that** IP with **its** prefix, and the helper reaches it over the **first free host in that subnet**. The live agent IP wins over the planned address; an operator override still wins over both.
- **Cancelling a restore now asks in a styled lightbox, not a browser `alert`.** Both cancel controls (live card + runs list) open the app's confirm dialog.

### Fixed

- **Switching a VM to automatic restore now queues it immediately when it was never successfully restored.** Previously the enqueue was skipped while another restore was running (so it waited for the next sync tick); now the run is queued the moment auto-restore is enabled (if the VM has no active run and has never passed), then the queue is kicked.

## [v3.1.54] — 2026-11-01

### Fixed

- **Cancelling a restore while it runs no longer fails with "VM is locked (create)".** Aborting the `qmrestore` left the target VM with a config lock, and the teardown then couldn't stop or destroy it. Now the abort **waits** for the restore task to actually stop, and the teardown **clears the config lock** (`qm`/`pct unlock`, root) before stopping and purging — so the environment is torn down cleanly.

## [v3.1.53] — 2026-11-01

### Changed

- **The sandbox honours the guest's real network size (no longer assumes /24), and the helper takes a free host in the guest's own subnet.** When a guest's IP is known — recorded from its guest agent, or set as an operator override — the restore now probes that IP with **its actual prefix**, and the helper's sandbox leg takes any host in that subnet that isn't the guest (not a fixed `+1` or a management-range address). The per-VM override field is now a **CIDR** (`ip` or `ip/prefix`, e.g. `10.0.5.3/26`); existing bare-IP overrides are migrated to an explicit `/24`. A guest with no known IP still falls back to the management-range DHCP scheme (helper `.254`, guest `.200`).

### Added

- **Optional per-VM VLAN for guests that tag internally.** When a guest's IP lives on a VLAN sub-interface (e.g. `eth0.20`), set the VLAN in the VM's restore settings: the restored guest's NIC keeps the env's isolated 9xx PVID and **trunks** that VID, and the helper's sandbox leg sits on it as an access port — so the guest's tagged frames reach the helper (PVE handles the tagging at the bridge; no in-container VLAN sub-interface needed). Left empty, nothing changes.
- **Clickable cluster and VM in the restore log.** Each row's cluster links to its cluster page; the VM links straight to that cluster page **with the VM expanded** for its restore settings.

## [v3.1.52] — 2026-11-01

### Changed

- **The restore helper's sandbox addressing no longer depends on the restored guest.** Previously the helper's sandbox leg took its address from the guest's recorded IP (or a per-MAC management-range pool), which left the leg on `0.0.0.0` whenever the guest had no usable IP yet — the exact chicken-and-egg the DHCP helper is meant to solve. Now both sandbox addresses are **fixed, derived from the management subnet**: the helper's own sandbox-leg IP is host `.254` and dnsmasq hands the restored guest a single management-range IP at host `.200`, over a one-address dynamic range bound to the sandbox interface only (never the real management network). The host reaches the guest at `.200` via a `/32` route on the sandbox leg, so probing works regardless of what the guest's own config says. Only one restore environment is live at a time (held environments drop their helper), so the fixed hosts never collide. A static probe override, when set, still wins.

## [v3.1.51] — 2026-11-01

### Fixed

- **Live progress no longer jumps straight to "booting/100%".** When discovering the restore's task UPID from the API task list, a *finished* restore task from a previous run of the same (reused) VMID could be matched — so the poller attached to an already-stopped task and the run raced to the booting phase at 100% while the real restore was still copying. Only a **running** restore task (no end time, newest) for that VMID is now matched, so the live percentage tracks the actual data copy.

## [v3.1.50] — 2026-11-01

### Fixed

- **A guest with no recorded IP can be reached and probed (the sandbox leg is no longer stranded on 0.0.0.0).** When there were no DHCP reservations, the helper's sandbox leg fell back to `0.0.0.0/24` — so it could neither serve DHCP nor probe anything. Now, when a guest has no recorded IP (and no override), each of its NICs is handed a known address from the **management range** by MAC via DHCP; the helper's sandbox leg gets a real management-subnet address, and the guest's assigned IP is probed over a `/32` route on the sandbox leg. (dnsmasq still binds only the sandbox interface, so it never serves the real management network.) Guests with a recorded IP or an override are unchanged; a purely static guest that ignores DHCP remains the guest-agent/recorded-IP case.

## [v3.1.49] — 2026-11-01

### Fixed

- **Live progress really moves now (not just a jump to 100% at the end).** Reading the restore task's UPID from the backgrounded `pvesh` output was unreliable (its stdout block-buffers and only flushed at completion), so the poll started too late. The UPID is now discovered from the **API task list** right after the restore is kicked, and polled over the fast API from the start — the percentage climbs during the copy.

### Added

- **Confirmation before cancelling a running restore.** The stop controls (live card + runs list) now ask "really cancel? the environment will be torn down" before aborting.

## [v3.1.48] — 2026-11-01

### Changed

- **A held (failed-but-kept) environment now discards its helper and keeps only the VM, freeing the management IP.** The helper is just a DHCP/probe sidecar; holding it for the whole retry window tied up the scarce management IP (the queue's gating resource). On hold the helper is now torn down and the run's `helper_vmid`/`mgmt_ip` are cleared, so the IP (and helper vmid) return to the pool immediately — only the VM's vmid and sandbox VLAN stay reserved. **Re-test** of a held env re-provisions a fresh helper (allocates an IP, provisions, probes) and tears it back down afterwards; a green re-test promotes as before. Inspect a held VM via the PVE console; a re-test gives it a networked helper again.

## [v3.1.47] — 2026-11-01

### Fixed

- **Live restore progress moves again (no longer stuck at 0%).** The hybrid started the restore with `pvesh create`, which runs the restore in the **foreground** — it blocks until the whole restore finishes, so the worker never polled the task *during* the copy and the percent stayed 0 until the very end. The restore is now kicked as root in the **background** (`pvesh create` via `nohup`/`stdbuf`), its task UPID is read as soon as it appears, and that UPID is polled over the fast API token — so the percentage climbs live again.

## [v3.1.46] — 2026-11-01

### Changed

- **Filters moved into the column headers, Excel-style.** Instead of a separate filter bar, each filterable column (Cluster, VM, Status, Trigger) has a small funnel in its header that opens a menu; the column header **lights up and shows the active value** when a filter is on it (e.g. "Status: limited"). A "Reset" clears all. Filtering stays server-side (`WHERE`+`LIMIT/OFFSET`+`COUNT`) and the selection is carried in the URL, so paging and the live auto-refresh keep it.

## [v3.1.45] — 2026-11-01

### Changed

- **Hybrid transport: the fast API token for everything, root SSH only where a token can't go.** Driving every PVE call over `pvesh`/SSH made the frequent reads (task status/log polling for progress, node/storage status, guest agent) slow. Those — and all token-safe writes (NIC rewrite, CD-ROM eject, start/stop/destroy, helper LXC create, template upload, task stop) — now go back over the keep-alive API token. Only the two root-only operations use SSH: the restore itself (`qmrestore`, which sets `hostpci`) and deleting `hostpci` before the start. The restore returns a task UPID that is then polled over the fast API, so progress updates are snappy again.

## [v3.1.44] — 2026-11-01

### Fixed

- **`/restore` is fast again, and the live progress updates reliably.** Since the switch to root SSH, the page fetched the restore host's live data (RAM ring, PBS entries, VM-match diagnostics) with several `pvesh` calls over SSH *synchronously on every load* — seconds per page, and the SSH contention also starved the worker's progress polling. Those host queries now run in a background thread with a short-lived in-process snapshot: the page renders instantly from the last snapshot and refreshes out of band, so nothing blocks on SSH. (Right after a deploy the host tile appears a second late on the first load, then stays warm.)

## [v3.1.43] — 2026-11-01

### Added

- **The restore-test log is now paginated and filterable, server-side.** The runs list shows 25 per page with prev/next and a "page X of Y · N runs" count, and a filter bar above it filters by **status**, **trigger**, **cluster** and a **VM name/VMID search** — all in SQL (`WHERE` + `LIMIT/OFFSET` + `COUNT`), so it scales to a large history instead of loading every row. Filters are carried in the URL (so paging keeps them, and the page survives the live auto-refresh). The live "running" card and the held-environments section are fetched separately, so they always show regardless of the table's page or filter.

## [v3.1.42] — 2026-11-01

### Changed

- **The status hover now spells out every probed IP, check by check.** Hovering a run's status icon shows the result word and then one line per probed IP with ICMP and each TCP port individually (`✓`/`✗`/`–`) — so a `limited` result shows exactly what worked and what didn't, across every IP of a multi-homed guest, instead of just the bucket word. (Previously the hover showed only the decisive IP's one line.)

## [v3.1.41] — 2026-11-01

### Added

- **Cancel a running restore.** Each running run has a stop control (on the live card and in the runs list) that aborts it cleanly: the worker polls the request in its long loops, stops the in-flight `qmrestore` task, tears the environment (VM + helper) down, and records the run as `cancelled` (no retry armed, no test row).

### Fixed

- **Never start (or tear down) a VM while its restore still holds the config lock.** A restore that is still running — e.g. after an app restart (deploy) resumed the tail, or a stale/duplicate task — made `VM … Start/Stop/Destroy` fail with "can't lock file" and could leave a powered-off VM behind. The pipeline (and the resume path) now wait for the VM's config lock to clear before starting; a cancel stops the task first so the lock releases and teardown succeeds.

## [v3.1.40] — 2026-11-01

### Changed

- **All PVE operations now run over root SSH (`pvesh`/`qmrestore`) instead of an API token.** An API token can never set raw PCI passthrough (PVE requires the literal `root@pam` user), so a VM with `hostpciN` could not be restored at all via the token. The transport is now a thin `PveSsh` that mirrors the REST API 1:1 through `pvesh get/create/set/delete … --output-format json` over the existing root SSH — the orchestration and its whole test suite are unchanged. Consequences: the restore runs as root (`pvesh create …/qemu -archive …` = `qmrestore`, which handles `hostpci`), the helper CT template is placed by SFTP into the storage's `template/cache`, and the API-token provisioning is no longer needed.

### Fixed

- **A VM with PCI passthrough can be restore-tested.** After the (root) restore, every `hostpciN` is removed from the config together with the NIC rewrite and CD-ROM eject, before the VM starts — the physical device doesn't exist / isn't free on the scratch host, so the sandbox VM boots without it.

## [v3.1.39] — 2026-11-01

### Changed

- **A failed restore now names the real reason instead of a bare "exit code 255".** Proxmox exits 255 for almost everything, with the actual error on the stderr lines above the "command … failed" line. The restore poller now keeps the task-log tail and includes it in the run error, and recognises the common causes with a plain-language lead: a **wrong PBS encryption key** ("backup decryption failed — the key on the restore host does not match this backup"), a missing **PBS permission**, a **certificate/fingerprint** mismatch, or **connectivity**. The decryption case is matched on the client's stderr, not on the command line (which always carries `--crypt-mode=encrypt`), so an unrelated failure of an encrypted backup isn't mislabelled.

## [v3.1.38] — 2026-11-01

### Fixed

- **A restored guest with a mounted ISO no longer fails to start.** `qmrestore` puts the disks on the target storage, but a CD-ROM still pointing at an ISO on the source cluster's storage (e.g. its NAS) is kept verbatim — and `VM … Start` then fails with "storage '…' does not exist". The sandbox-boot prep now ejects every CD-ROM that still has a backing volume (set to `none,media=cdrom`) together with the NIC rewrite, before the VM is started. A restore test boots from disk and never needs the ISO.

## [v3.1.37] — 2026-11-01

### Changed

- **Compact runs table: Status and Trigger are now icons with hover detail; no column wraps.** The wide "Fortschritt" column is gone. **Status** is a single glyph (✓ passed, ✗ failed, ! error, ◐ limited, ‖ held, … queued, ⟳ + live % running), colored by state, with a hover tooltip carrying the decisive check breakdown (`passed — ICMP ✓ · :80 ✓ · :443 ✓`) or the error message. **Trigger** is an icon (pointer = manual, clock = scheduled) with a hover label. Cells no longer wrap, so cluster names and timestamps stay on one line.
- **One check line per test, not one per IP.** A multi-homed guest (e.g. a firewall) is probed on several IPs, but the result is decided by the primary/detected IP; the table (now the Status hover) shows only that decisive line instead of one row per IP.

## [v3.1.36] — 2026-11-01

### Fixed

- **Old helper CT templates are cleaned up instead of piling up.** Every agent change uploads a new content-hashed template (`restore-helper-<hash>.tar.gz`); the previous ones were never removed and accumulated on the restore host's storage. Provisioning now prunes stale helper templates, keeping only the current one — it only ever deletes volumes matching `restore-helper-<hash>.tar.gz`, never other templates. The existing pile is cleared on the next restore run (the prune runs early in provisioning, even if the run later fails).

## [v3.1.35] — 2026-11-01

### Fixed

- **The helper's management leg is no longer intermittently unreachable after a re-run.** The helper reuses the same management IP across runs but got a fresh random MAC each time, so the upstream gateway kept a stale ARP entry (IP → a destroyed helper's MAC) and black-holed the new helper until that entry expired — the leg was reachable on a cold cache and dead right after a prior run (the "worked once, then times out" pattern). The management leg now gets a **stable MAC derived from its IP** (`02:00:` + the address bytes), so the gateway's ARP entry stays valid across helper re-creations.

### Added

- **Inside-the-helper network diagnostic when the agent is unreachable.** If the management leg times out, the run error now includes a snapshot taken *inside* the container (host SSH, failure path only): its IPv4 addresses, routes, and whether it can reach its own gateway — so an unreachable helper names the actual cause (IP not applied inside vs an L2/VLAN/ARP problem) instead of a bare "not reachable".

## [v3.1.34] — 2026-11-01

### Fixed

- **The helper's dnsmasq setup no longer crashes the agent, and actually serves DHCP.** With the helper reachable again (v3.1.33), the `/dnsmasq` step surfaced its real problems: (1) it fell back to `systemctl`, which doesn't exist on the Alpine/openrc helper, so a missing binary raised `FileNotFoundError` and returned HTTP 500; (2) the generated `dhcp-range` used invalid syntax (`<ip>,<ip>,static,infinite`) that dnsmasq rejects, so DHCP would never have started. The agent now runs dnsmasq **directly** (no `rc-service`/`systemctl`), managing it via its own pidfile, and reports a clear `ok:false` instead of crashing if it can't start. The config uses valid **static-mode** ranges (`<subnet>,static,<netmask>,infinite`) that serve only the per-MAC reservations.
- **dnsmasq binds the sandbox leg only (`interface=sbx`).** Now that the helper is always dual-homed, binding every interface would make it answer DHCP on the real management network whenever the guest's subnet overlaps the management subnet — a rogue DHCP server. It is now pinned to the sandbox interface.

### Changed

- **The helper template no longer auto-starts dnsmasq at boot.** A boot-time instance (default config) would bind the interface before the agent could start its own per-run instance; the agent now solely owns dnsmasq.

## [v3.1.33] — 2026-11-01

### Fixed

- **The helper is no longer unreachable when the guest's IP falls in the management subnet.** `helper_legs` had a "single-homed" shortcut: when a restored guest NIC was numerically in the management subnet, the helper got **only** a sandbox-VLAN leg (the isolated, portless bridge) carrying the management IP — so the container ran but its management IP was stranded on a bridge the app can't reach ("agent unreachable although it's running"). The shortcut conflated IP-subnet with L2 segment; the guest lives on the isolated sandbox VLAN, so a single leg can never reach both guest and app. The helper is now **always dual-homed** (sandbox leg serves the guest, management leg on the real interface carries the mgmt IP + gateway). When the subnets overlap, the in-container agent pins a `/32` host route for each probe target onto the sandbox leg, so probes still egress the right interface despite the duplicate connected route.

### Changed

- **The helper is provisioned first and must be reachable within 60 s, before the restore starts.** A restore is expensive (minutes, many GB); there's no point paying for it if the helper that has to serve the guest's DHCP and answer probes never comes up. The pipeline now brings the helper up first and fails fast if its agent isn't reachable within a hard 60-second wall-clock cap (previously the wait could stretch, and the restore ran before the helper was known-good). This reverses v3.1.32's VM-boot/helper overlap; the overlap can return once reachability is proven solid.

## [v3.1.32] — 2026-11-01

### Changed

- **The restored VM now starts *before* the helper is provisioned, so the two waits overlap.** Previously the pipeline fully provisioned the helper (create LXC → wait for its agent → push dnsmasq) and only then booted the VM — the helper wait sat entirely on the critical path. Now the VM begins its (much longer) boot first and the helper comes up alongside it; dnsmasq is serving long before the guest OS requests DHCP, so the helper wait disappears behind the boot. The health check also polls every 1s (was 2s) and returns the instant the agent answers.

### Fixed

- **The runs-table row now updates its progress live, not only the ring.** The live-refresh updated the running card but left the row in the Restore-Tests list stuck at its page-load percent (e.g. 0% while the ring showed 100%). The row's percent, phase and throughput now update in place on every poll.

## [v3.1.31] — 2026-11-01

### Added

- **Retry icon in the restore-test log.** A run that didn't pass (failed/error/limited) now shows a ↻ button in the runs list that re-queues a fresh restore test **for that VM** (not a replay of that exact run) — the same eligibility-checked manual trigger as "Restore-Test starten". Held runs keep their own retest/promote/reap actions.

## [v3.1.30] — 2026-11-01

### Fixed

- **A failing restore now names the real reason instead of a bare "HTTP Error 500: Internal Server Error".** The helper agent catches its own exceptions and returns the cause (plus a short traceback) with a 500, but the app's agent client used raw `urllib` and discarded that body — so any agent-side failure surfaced as an opaque HTTP 500. The client now reads the agent's response body and raises it verbatim (naming the endpoint, `/dnsmasq` or `/probe`), the same way the PVE/PBS API client already surfaces Proxmox error bodies.

### Changed

- **Helper agent hardened.** `/etc/dnsmasq.d` is created if missing before the DHCP config is written; a malformed TCP port is skipped instead of failing the whole probe; a failed `dnsmasq` restart is reported back (`{"ok": false, "dnsmasq_error": …}`) and surfaced as a clear run error ("helper dnsmasq setup failed: …") rather than being swallowed, since without DHCP the guest never gets its IP.

## [v3.1.29] — 2026-11-01

### Changed

- **`/restore` shows a restore that starts after the page loaded, without a manual reload.** The live card previously polled only if a restore was already running at load; it now polls the page unconditionally and brings the card in as soon as a run appears (and clears it when it finishes).
- **The VM's restore settings show the detected IP (read-only) next to the override.** The IP found on the last run (recorded/override/guest agent) appears, non-editable, in the column before "Primary IP (override)". The "Restore-Test starten" button moved to its own row below, right-aligned.

## [v3.1.28] — 2026-11-01

### Fixed

- **A VM with no recorded IP is no longer an instant "limited" one second after start.** The probe loop used to bail immediately when it had no IP. It now resolves the target per iteration — recorded/override IP, otherwise the restored VM's **QEMU guest agent** (which answers once it has booted) — and waits within the 5-minute window instead of giving up.
- **A guest must be stopped before it is destroyed.** `destroy` now always issues a stop and waits for the guest to be down before purging (previously the stop was skipped when a status read right after start didn't yet say "running", so the VM delete failed).

### Added

- **Guest-agent IP discovery for restored VMs** (`agent/network-get-interfaces` over the API): the restored VM's IP is read from its agent after boot, and the helper adds a sandbox address in that subnet so it can reach and probe it — no reliance on a pre-recorded IP.

## [v3.1.27] — 2026-11-01

### Fixed

- **Restore tests no longer get stuck on "limited" when ports are actually open.** The helper agent returned the per-port results under the key `tcp`, but the classifier reads `ports` — so every TCP port was counted as closed regardless of reality, and a run could never reach "passed". The agent now returns `ports`. (The probe loop itself was already correct: it keeps re-probing every few seconds until all checks pass or the 5-minute window elapses — it does not give up at the first partial result.)
- **A changed helper image is actually redeployed.** The uploaded template name now carries the image's content hash, so a new image (e.g. this agent fix) uploads as a new template instead of silently reusing the stale one already on the host.

### Added

- **Per-check detail on each restore run** — ICMP and every TCP port shown individually with ✓/✗, so "limited" says exactly what answered and what didn't.

## [v3.1.26] — 2026-10-31

### Fixed

- **Teardown no longer hangs on a restored VM that won't ACPI-shut-down.** A restored production VM has no working guest agent in the sandbox, so the graceful shutdown timed out (60 s) holding the VM's config lock, which then blocked the destroy — leaving the VM (and the helper) behind. Teardown now hard-stops and destroys (no graceful shutdown).

### Changed

- **The reachability probe now retries every 5 s for the full 5-minute window** (was every 30 s). ICMP often answers before services finish binding, which produced a premature "limited"; probing every 5 s catches late-starting ports within the window.

## [v3.1.25] — 2026-10-31

### Fixed

- **The helper's management leg now gets a netmask and gateway.** Both were hardcoded (gateway empty, /24), so the leg couldn't route to the app across subnets and the agent was unreachable. They are now real fields in Settings → Restore (Netzmaske, Gateway) and applied to the management leg. (The sandbox leg stays isolated — no gateway.)
- **The helper container is torn down after a failed run.** PVE refuses to destroy a *running* container, so the delete silently failed and the helper lingered (only the restore VM got a shutdown first). `destroy` now stops the guest and waits for it to stop before purging — for the helper, the restore VM, and the reaper.

## [v3.1.24] — 2026-10-31

### Fixed

- **The helper-image Docker build actually works now.** v3.1.23's build stage used `apk add --root --initdb`, which can't resolve packages in a fresh root (no keys/index) and failed `docker compose build` on the host, so v3.1.23 never deployed. The stage now installs into the Alpine builder and packs its rootfs as the CT template (validated: the 20 MB image lands at `/app/assets/restore-helper.tar.gz`).

## [v3.1.23] — 2026-10-31

### Changed

- **The restore helper template is now fully self-provided — nothing to prepare or upload.** The helper image (Alpine + python3 + dnsmasq + the probe agent) is built into the app container (a Docker build stage) and the app uploads it to a `vztmpl` storage on the restore host via the API on first use (idempotent), then creates the helper from it. No operator steps, no SSH, no manual template. Removes the previous `helper_template` requirement.

## [v3.1.22] — 2026-10-31

### Changed

- **The restore helper is now driven over its management IP, not SSH `pct exec` (direction A, step 1).** The helper runs a small HTTP agent (`restore_helper_agent`, baked into its template); the app creates it via the API token, then POSTs the DHCP config and reads probe results over HTTP. No `pct exec` for setup or probing — a step toward the API-only (no-SSH) goal.
  - **One-time setup:** rebuild the helper template so the agent is baked in — `scripts/build-helper-template.sh` produces the tarball; upload it to a `vztmpl` storage and point `restore_server.helper_template` at its volid.
  - **Requirement:** the app must be able to reach the helper's management IP (that is the purpose of the management leg). If it can't, provisioning fails fast with a clear message rather than hanging.

## [v3.1.21] — 2026-10-31

### Fixed

- **The probe helper is created entirely through the API token — no SSH.** The real cause of `Only root can pass arbitrary filesystem paths` was the `ostemplate` being an absolute path; a non-root token may pass it only as a storage **volume id**. The template is now resolved to its volid (a volid is used as-is; a path is matched by filename against the host's listed CT templates), so creation works via the token, with the rootfs on the first selected container-capable (`rootdir`) target storage.

### Changed

- **The restore-tests list has its own Cluster column** (e.g. `pve-kiel` · `srv01-kiel`) instead of only the VM name.

## [v3.1.20] — 2026-10-31

### Fixed

- **Restore progress no longer freezes partway.** The task-log poll fetched without paging, so Proxmox returned only its first ~50 lines and the percentage stuck (e.g. at 34%) while the restore finished on the host. It now pages through the log with `start`/`limit`, and understands Proxmox's own `progress N% (read … bytes …)` lines (the previous parser only knew the `(X of Y)` form).

### Changed

- **The live restore card shows the real VM and the current step, and refreshes itself.** It now reads `cluster:vm-name` (e.g. `berlin:fw-central`) instead of an internal id, shows the current phase — Restoring → **Finalizing volumes (cache flush)** → Adjusting network → Helper container → Booting → Checking reachability — and polls every 3 s so it updates without a manual reload. The long silent stretch after `restore image complete` is the post-copy volume rescan and the target storage flushing its write cache (slow disk), now shown as its own step rather than a frozen 100%.

## [v3.1.19] — 2026-10-31

### Changed

- **The probe-helper container lands on a real target storage, created by the API token — no SSH, no `local`, nothing extra to configure.** It picks the first selected target storage (in your order) that accepts LXC containers (`rootdir`), skipping an images-only one if needed, and is created the same way the VM restore is (API token, `storage` set). The previous "Only root can pass arbitrary filesystem paths" was the missing/invalid storage, not the token. If no selected storage accepts containers, the run fails with a clear message instead of a cryptic one.

## [v3.1.18] — 2026-10-31

### Changed

- **The restore-server rings (on the overview and `/restore`) show only the selected target storages.** Previously every image-capable storage on the node appeared; now it's just the ones ticked in Settings → Restore (RAM is always shown).

### Fixed

- **Pipeline lint fix:** an unused variable left v3.1.17 failing `ruff check`, so it didn't deploy. Folded in here; the v3.1.17 helper-over-SSH fix applies.

## [v3.1.17] — 2026-10-31

### Fixed

- **The probe-helper container is created over root SSH, not the API token.** Restoring the guest itself works, but building the little dnsmasq/probe helper LXC through the API token failed with `Only root can pass arbitrary filesystem paths` — Proxmox lets only root pass an `ostemplate` path/volid. The helper already uses root SSH for all its other setup, so it is now created with `pct create` over SSH. Its rootfs storage defaults to the node's `local` and can be overridden with `restore_server.helper_storage`.

## [v3.1.16] — 2026-10-31

### Fixed

- **`/restore` diagnostic no longer reports "keine VM gematcht" for every datastore.** The diagnostic's two queries wrote `FROM backup_events be, unnest(be.locations) … JOIN vms …`, where the comma puts `backup_events` out of scope for the `JOIN`'s `ON be.vm_id`; Postgres raised `invalid reference to FROM-clause entry for table "be"`, the route swallowed it, and nothing showed as matched — even though the real restore matcher (a separate, un-joined query) matched fine and restores ran. Both queries now join `backup_events` first and `CROSS JOIN unnest(…)`, so the diagnostic reflects reality, including the per-VM location list with a ✓ on reachable ones.

## [v3.1.15] — 2026-10-31

### Fixed

- **Deploy fix for v3.1.14:** a missing blank line failed `ruff format --check` in the pipeline, so v3.1.14 never shipped. No behaviour change; the v3.1.14 notes below apply.

## [v3.1.14] — 2026-10-31

### Fixed

- **PBS servers are matched by host name, never by certificate fingerprint.** With ACME/Let's Encrypt the certs rotate every few months; once a stored fingerprint went stale, the same PBS stopped being recognised, so a VM's recorded backup location and the restore host's datastore no longer matched and **nothing was restorable** ("keine VM gematcht"). Identity is now purely host name / alias / resolved IP, which is stable across cert renewals. (A sync re-keys each VM's stored locations.)
- **Restore with no target storage fails with a clear message** instead of Proxmox's cryptic `storage ID '' cannot be shorter than 2 characters` (HTTP 400). Tick a target storage in Settings → Restore.
- **`/restore` diagnostic also lists the backup locations recorded across all VMs**, with a ✓ on the ones the restore host can reach — so any remaining mismatch is visible at a glance, no guessing.

### Changed

- **Overview: the restore-server card sits at the normal gap** below the KPI tiles (it had a doubled top margin).
- **Expanded VM detail: the collapse control is an arrow only** (the "Einklappen" label appears on hover), and both boxes (Backup-Historie, Automated Restore Settings) now end at the same width, each clearing the arrow's gutter.

## [v3.1.13] — 2026-10-31

### Fixed

- **Restore failures now show which parameter Proxmox rejected.** Write calls (e.g. the restore `POST …/qemu`) downgraded every HTTP 4xx to a bare connection error — the `HTTPError` was caught by the transport's broad `except OSError` (it subclasses `OSError`) and re-raised without the response body. So a real "Parameter verification failed" arrived with no detail. The body is now preserved, so the run's error names the offending field.
- **Expanded VM detail: the Backup-Historie and Automated Restore Settings boxes are visible again.** Their border used `--line`, which is nearly invisible against the highlighted (tinted) detail-row background; they now use the brighter card border on a plain panel fill.
- **The four backup-history charts stay on one row** (Größe · Dauer · Durchsatz · Wiederverwendet) instead of wrapping; they halve to two columns only on phones.
- **"Restore-Test starten" sits on the row baseline**, bottom-aligned with the inputs beside it instead of floating at the top of the grid cell.

## [v3.1.12] — 2026-10-31

### Changed

- **Per-VM Automated Restore Settings save on change** — the "Speichern" button is gone; toggling Auto, changing the Turnus/Retry/ports/IP all persist immediately (background save, no reload, brief confirmation). The "Restore-Test starten" button moved into the settings grid (first cell of the second row).
- **Hold-on-failure confirm dialog tidied:** Cancel on the left, Confirm on the right, and the "don't warn again today" checkbox sits inline with its label (no wrap) above the buttons.

## [v3.1.11] — 2026-10-31

### Fixed

- **Teardown no longer blindly shuts down / destroys a VM that doesn't exist.** A run that errored before the restore left no VM, yet teardown still issued a shutdown (spamming "unable to find configuration" on the PVE host). It now checks existence first; the reaper remains the safety net.
- **Restore-runs list shows the VM name and the error reason.** It showed an internal id and only "error"; now it shows `name (vmid)` and, for failed/errored runs, the actual reason (from the run's checks) inline and on hover.

### Changed

- **`/restore` diagnostic now lists the matched VMs** per detected backup location (as `cluster:vm`), or "no VM matched" — so it's immediately visible whether a location maps to any VM and what would be restored from where.
- The queue pause/resume ring sits far right in the restore-host row.
- **Per-VM detail:** Backup history and Automated Restore Settings are each in their own bordered box with the heading breaking the border line, consistent with the cards elsewhere.

## [v3.1.10] — 2026-10-31

### Added

- **Per-VM restorability in the VM list.** When the restore server has no matching backup for a VM, the restore-test column shows a red ✗ and the "Automated Restore Settings" offer Auto only for VMs it can actually restore (otherwise a note explains why). Computed against the restore host's cached PBS locations — no live call, no page block.
- **Restore-host diagnostic on `/restore`:** an expandable list of the restore host's PBS datastores and the canonical backup location each resolves to, flagging any that don't map to a registered PBS connection — to see exactly why a VM matches or not.

### Changed

- **`/restore` restore-host panel is now all rings:** queue pause/resume became a ring control (▶ / ❚❚ with a label), RAM is a ring like the storages, and the storages follow the configured order. Dropped the page's "Restore-Tests" H1; the runs section is now titled "Restore-Tests".
- **Dashboard restore-server card** rebuilt from the same ring component as `/restore`: queue state as a labelled column on the left, utilization rings right-aligned with even spacing, tighter symmetric padding.

## [v3.1.9] — 2026-10-31

### Fixed

- **Auto-restore matching now actually matches** — the core fix. A VM's eligibility is decided against its **real** backup locations (`backup_events.locations`, incl. offsite) using the exact same identity the protection/offsite column uses: the PBS certificate fingerprint resolved to the registered connection (fallback to hostname/aliases/DNS), compared 1:1 against the restore host's PBS datastores. Previously it compared a cluster-level target's hostname against a fingerprint key, so nothing matched and nothing ran. Let's-Encrypt-safe: the persistent key is the connection name, not the rotating fingerprint.
- **A manual restore test is refused when the VM has no matching backup** on the restore server — it is never queued (auto already filtered this; manual did not). A clear message explains why.
- **Fixed the disk-fit check** silently short-circuiting since the capacity view switched storages to a list (it indexed them as a dict and fell into its except → always "fits").

### Added

- **Delete queued runs** from the queue (a remove button on each queued run).

### Changed

- **Dashboard restore-server card:** queue state and the utilization rings are now equal-width columns with even spacing; the rings follow the configured storage preference order; tighter, symmetric padding (no gap above "Queue bereit").

## [v3.1.8] — 2026-10-31

### Changed

- **Target-storage changes save instantly.** Ticking a target, changing a disk class, or dragging to reorder now saves on the spot via a background request — no bottom "Speichern", no page reload (a brief "Gespeichert" confirmation shows).
- **Dashboard restore-server status redesigned** into one tidy card: queue state on the left (click-through to `/restore`), utilization rings on the right, evenly spread. The rings now have a visible neutral track so a near-empty storage still reads as a ring instead of a faint circle.

## [v3.1.7] — 2026-10-31

### Changed

- **Per-VM restore settings grid:** the cell under "Auto" is left empty and "Primäre IP (Override)" moves to the far-right cell of the second row.

## [v3.1.6] — 2026-10-31

### Changed

- **Disk-type icon now shows on `/restore` and the dashboard**, next to the connection-type icon, defaulting to std-ssd like the settings table (image-capable storages always carry a class).
- **Less chrome:** dropped the "Restore-Tests", "Queue" and "Auslastung" headings on the dashboard, and renamed the `/restore` section "Host-Kapazität" → "Restore Host".
- **Per-VM panel:** the whole "Automated Restore Settings" block is omitted when the VM has no backup (nothing to restore-test), not just the Auto checkbox. Fixed the clipped Backup-Frequenz select (height).

## [v3.1.5] — 2026-10-31

### Fixed

- **Menu-bar restore icon colour is now visible and correct.** It used theme tokens that were a dark green on the dark header in light mode (invisible), and on `/restore` the active-link style overrode the colour (icon stayed white). Now it uses bright header-appropriate colours defined after the active/hover rules (so they win on the active page too) and a thicker stroke so the state reads clearly.

## [v3.1.4] — 2026-10-31

### Fixed

- **Auto is only offered when the VM has a backup.** A VM with no backup (e.g. a template) can't be restore-tested, so its Auto checkbox is replaced by a muted "kein Backup" hint.
- **Enabling Auto starts a due test promptly.** Saving the policy now kicks the restore queue, so a VM that is already due (e.g. never restore-tested) is picked up immediately instead of waiting for the next sync tick. (The due calculation was already relative — never-tested = due now, otherwise last successful test + cadence — not anchored to calendar boundaries.)
- **Layout:** the per-VM restore settings now lay out as two tidy aligned rows (4 columns), and the Backup-Frequenz select no longer stretches the full width.

## [v3.1.3] — 2026-10-31

### Fixed

- **A deployment no longer interrupts a running restore.** The restore itself is a PVE task on the scratch host, independent of this app — but on restart the app used to mark any `running` run as `error`, which un-owned its VMs and exposed them to the hard reaper. Now the restore task's UPID is persisted, and on startup the app **re-attaches** to the still-running task and resumes the pipeline (re-polls progress, rebuilds the cheap helper, probes, finalizes) instead of orphaning it; the restore VM is never destroyed on resume. A run is only marked error on startup when the restore server is no longer configured (so it can't be resumed or reached). Shutdown stays non-blocking (`wait=False`), so deploys aren't held up by a long restore.

## [v3.1.2] — 2026-10-31

### Changed

- **Per-VM restore settings form** reworked to a uniform grid: every field is a heading with its control below (checkboxes too), so it lines up in two rows. "ICMP nötig" → "ICMP"; "Wiederhergestellte VM bei Fehler behalten" → "VM bei Fehler behalten"; Retry now sits right after Turnus. Actions are right-aligned with "Restore-Test starten" before "Speichern".

## [v3.1.1] — 2026-10-31

### Fixed

- **Disk-class icon now shows everywhere.** The operator's disk class is kept for every image-capable storage (not only ticked targets), so the coloured disk-type icon appears next to the connection-type icon on `/restore`, on the dashboard, and in the settings table. The `/settings#restore` table now lists only image-capable storages (so `local` is gone), shows both icons **before** the name, swaps the icon live when the disk-class dropdown changes, and the dropdown uses short labels (`entp-ssd`, `std-ssd`) with the full name on the icon hover. Fixed the row-height offset (a `display:flex` cell broke table alignment).
- **Stable storage order.** Storages on `/restore` and the dashboard now always follow the configured preference order instead of PVE's arbitrary listing order (which shuffled on reload).
- **Menu-bar restore icon** now also colours the idle state (green), alongside amber (paused), red (host unreachable) and the spin (running).

## [v3.1.0] — 2026-10-31

### Added

- **RAM-aware scheduling.** The restore scheduler now reads each guest's configured RAM (`maxmem`, captured during PVE sync) and only starts a restore if the guest fits the host's free RAM while leaving the host its reserve — **10%, at least 10 GB**. A guest that doesn't fit right now is skipped and the next one tried; a pass ends once nothing fits and is retried on the next sync (no busy-spin). Disk-fit on the target storage is checked as before.
- **Single-leg helper optimisation.** When a restored guest's IP is in the same subnet as the helper management range, the helper is provisioned with one leg instead of two (it serves DHCP/probe and management on the same interface).
- **Menu-bar restore indicator.** The restore icon in the top bar reflects queue state: neutral when idle, amber when paused, red when the host is unreachable, and it spins while a restore runs.
- **Dashboard restore tiles.** A `Restore-Tests` group (shorter labels, no repeated "Restore") plus two server tiles: queue activity (running VM, %, ETA, waiting count) and host utilisation as fill rings for RAM and each image-capable storage. The dashboard reads a cached host snapshot, so it never blocks on the restore host.

### Changed

- **One field governs restore timing.** The restore cadence (Turnus: month/quarter/half-year/year) is now also the compliance due-interval (30/91/182/365 days); the separate criticality-based "Restore-Intervall" is gone. Per-VM panel reworked: backup history on top, then "Automated Restore Settings" with a single cadence field and a `Speichern` button.
- **VM-list restore column** now shows symbols — auto on/off, cadence, and a coloured dot for the last run result (green/blue/yellow/red, neutral ring = never tested).
- **`/restore` capacity view** redesigned: RAM meter (fills green→amber→red, 10% host reserve marked), fill rings for image-capable storages only (connection-type and disk-class icons, sizes at two significant figures), and running restores with live progress and ETA. The "Jetzt testen" action is now "Restore-Test starten" with a two-step confirm; enabling "keep the restored VM on failure" warns (debug only, with "don't warn again today").
- **PDF report slimmed** — one summary row per VM instead of one row per backup event, so it generates quickly at thousands of backups instead of timing out.
- **Settings polish:** PVE/PBS sync icons moved before the names with URL + date folded into their hover; the restore config shows storage icons, management/sandbox swapped, gateway/netmask dropped (always /24), and the token button sits inline on the API row.

## [v3.0.13] — 2026-10-31

### Changed

- **Restore-server settings, tightened UX.** Target storages now show **Used/Free** per storage at two significant figures, rounded down ("430 GB", "1,9 TB", "36 TB") — no noisy decimals. Rows carry a **drag handle** so the fill order can be set by dragging (order = row order). Long inline help is gone; the explanation lives in the (?) next to each heading, including the "SSH only" note on the SSH-Zugang heading.
- **Save feedback is a brief modal**, centered, showing "Gespeichert" (or "Nicht gespeichert") together with the live connection-test state — instead of a line appended at the bottom after the page jumped to the top. The connection test now runs automatically after every save (and after "Token neu erzeugen"), so a fresh token is verified immediately.
- **Token id shortened** to `b-sentinel` (was `bsentinel-restore`). The "Verbindung testen" result icon now sits to the left of the button.
- **Dropped the gateway and netmask fields** from the management network — the sandbox never routes outside, so there is no gateway and the mask is always /24 (set internally). Removed the separate SSH host-key row (the key is still pinned automatically in the background).

## [v3.0.12] — 2026-10-31

### Fixed

- **Token provisioning now runs instead of silently failing.** "Token neu erzeugen" aborted with `KeyError: 'api_url'` before it ever reached the PVE host: `build_server` was called with the SSH-only config used during provisioning and demanded an `api_url` the config does not carry yet. No token was created, the stale (invalid) secret stayed in place, and the API returned 401 on `/nodes` and `/storage` while the UI still showed green. `build_server` now tolerates a missing API block (SSH-only provisioning builds the API client lazily with empty credentials), so the token is created over SSH as intended.
- **Provisioning failures are now visible.** The settings page showed a generic "Invalid configuration" and the real cause only appeared in the server log. The actual error (type + message) is now stored and shown inline next to the save button.

## [v3.0.11] — 2026-10-31

### Fixed

- **Token provisioning actually creates the token now.** It used `pveum user token add … --output-format json`, which errored (so no token was created) after a destructive `remove` had already deleted the previous one — leaving the host with no token while the UI still showed green and the API returned 401. Now it uses `pvesh create` (reliable JSON), is non-destructive (create first, delete+recreate only on conflict), tolerates leading warnings in the output, and logs the resulting secret length.

## [v3.0.10] — 2026-10-31

### Changed

- **No more API fields — SSH is all you enter.** The restore server is configured with SSH access only; the app derives the API URL from the host and **provisions the API token itself over SSH** (`pveum user token add … --privsep 0`, so the token has full access and all target storages are visible). The provisioned token + derived URL are shown read-only with a "Renew token" button. Settings now place SSH-Zugang and Ziel-Storage side by side.

### Fixed

- **Target-storage listing.** Queries both the node storage status and the datacenter `/storage`, surfaces the real error when all sources fail, and distinguishes "only PBS source datastores visible" from a genuine empty list. A per-storage log line shows exactly what the host returns.

## [v3.0.9] — 2026-10-31

### Fixed

- **Connection-test timestamp is now human-readable** (local `DD.MM.YYYY HH:MM`) in the result tooltip, not a raw ISO string.

## [v3.0.8] — 2026-10-31

### Changed

- **Restore-server settings, tidier still.** "Verbindung testen" moved to the top-right of the panel; its outcome is now a single ✓/✗ icon beside it (hover shows the timestamp, or the failed checks). Three traffic-light dots (API, SSH, host-identity) sit at the headline — the verbose check list is gone. "Speichern" moved to the bottom-right. API URL spans its own full-width row; SSH Host spans full width with User/Port beneath it.

### Fixed

- **Target storages failing silently.** The listing now queries both the node storage status and the datacenter `/storage` config (so storages one source omits still show), and — crucially — if every source errors it surfaces the real error instead of a misleading "no storages found".

## [v3.0.7] — 2026-10-31

### Changed

- **SSH host key: no longer shown.** The pinned key value cluttered the layout and interests no one — the field now shows only "✓ pinned" with a clear button.

## [v3.0.6] — 2026-10-31

### Changed

- **Restore-server settings, compact & tidy.** API-Zugang/SSH-Zugang sit side by side, as do Sandbox-Netz/Management-Netz; each is a uniform two-column grid so VLAN and IP von/bis pairs stay on one line (sandbox bridge on its own line). Long hints (server, management, storage) and the Token-ID note moved into instant **(?) tooltips** at their headlines.
- **SSH host key** is no longer a text field: it is auto-pinned on the first connection test, shown with a green check, and cleared with a single button.
- **Cluster settings page, compact.** Dropped the redundant per-cluster title, put PVE URL / registration on one line, and tightened the PBS sub-cards (namespace + aliases + save on one row).
- **Per-VM auto-restore controls** in the cluster view now flow compactly instead of a sparse column.

### Added

- **API/SSH reachability traffic-light dots** before the restore-server headline, reflecting the last connection test.

### Fixed

- **Target storages not listed though API/SSH work.** The enumeration no longer pre-filters by the "images" content flag (all non-PBS storages are offered) and surfaces the real error instead of a blanket "none found".
- **Stale CSS after a deploy.** HTML pages are now sent `no-cache`, so the browser always picks up the current asset cache-buster — no manual reload needed.

## [v3.0.5] — 2026-10-31

### Changed

- **Restore-server settings layout.** Sandbox-Netz and Management-Netz now sit side by side, each a fixed two-column grid so the VLAN and IP "von/bis" pairs always stay on one line (no wrapping); the sandbox bridge is on its own line above the ranges.

## [v3.0.4] — 2026-10-31

### Fixed

- **SSH host key is now pinned automatically (trust-on-first-use).** The first connection scans the scratch host's key, stores it, and verifies against it from then on (`RejectPolicy` stays in force, so a later key change is rejected) — no more "Server not found in known_hosts" and no manual host-key entry needed. The host-key field remains for pre-seeding or overriding.
- **Saving the restore-server config kept you on it.** The panel lacked the `id="restore"` anchor the tab logic uses, so the `#restore` redirect fell back to the Clusters tab; it now stays on the Restore-Server tab.

## [v3.0.3] — 2026-10-30

### Fixed

- **Restore-server SSH key parsing.** The connection used an RSA-only loader, so Ed25519/ECDSA or OpenSSH-format keys failed with "unpack requires a buffer of 4 bytes". It now tries Ed25519, ECDSA and RSA (PEM or OpenSSH).
- **Spurious HTTP 401 on the API token.** Credential/endpoint fields are now trimmed of stray whitespace/newlines (common when pasting a token secret), which otherwise produced an invalid `PVEAPIToken=…=SECRET\n` header. The SSH private key is left untouched.

### Added

- **SSH host-key pinning** for the restore server: an optional field for the host's public key (e.g. from `ssh-keyscan`) so the connection verifies the host without relying on a system `known_hosts` — `RejectPolicy` stays in force. The "Test connection" result now shows the token principal (secret redacted) so a wrong realm/ID is easy to spot.

## [v3.0.2] — 2026-10-30

### Changed

- **Restore-server target storages are now enumerated by the app** from the scratch host (name + PVE type); the operator only ticks which to use and assigns each a disk type (enterprise-ssd / standard-ssd / sas-hdd / sata-hdd) — no more typing storage names. Falls back to the saved assignment when the host is unreachable.
- **Restore-server settings use one uniform field grid** and lost the redundant outer card box (matching the cluster tab).

### Added

- **"Test connection" button** for the restore server: a read-only check of the API token (list nodes), the SSH key, and the host-identity interlock, with per-check results shown in Settings.

## [v3.0.1] — 2026-10-30

### Added

- **Resource-aware queue draining.** A restore whose estimated footprint does not fit the target storage's free space right now is **skipped** so smaller due runs proceed; it stays queued and is retried on a later pass (management-IP exhaustion still makes the whole queue wait). Completes the §15 skip/wait behaviour.

## [v3.0.0] — 2026-10-30

### Added

- **Automated restore testing.** A dedicated PVE-Restore scratch server now restores each enabled VM's latest *complete* backup on a per-VM schedule (month / quarter / half-year / year; default half-year), boots it in a fully isolated sandbox, verifies it comes up on its real IP(s), then tears everything down — turning the manual restore-test record into a verifiable, automated one. Highlights:
  - **Exact matching** of a VM's backups to the scratch host's local PBS datastores on the 3-tuple `(PBS name, datastore, namespace)`; VMs with no local (offsite) copy are shown as *not auto-restorable* and never queued.
  - **Isolated sandbox** per environment: a portless, VLAN-aware bridge with one VLAN tag per environment and a dual-homed helper LXC running dnsmasq (hands the guest its angestammte IP by MAC) + a probe agent, reachable by the worker over a separate static management network (no DHCP). The helper never routes between legs, so the restored VM cannot escape the sandbox.
  - **Verification** from inside the sandbox: ICMP by default, plus optional per-VM TCP port checks; result `passed` / `limited` / `failed`.
  - **Live progress** (percent, ETA, throughput) with no fixed restore timeout — abort only on a task error or a genuine stall (adaptive backstop), so a 36 TB restore is never mistaken for a hang.
  - **Single-slot queue** (never two active tests at once) with resource-aware skipping (RAM/disk) and management-IP-exhaustion waiting; `failed`/`error` do not reset the due clock and re-queue on a retry cadence (default 1 week) with a notification.
  - **Hold on failure**: keep a failed environment up for manual inspection (coexisting, bounded by host RAM/disk), re-test after a fix, then promote to a documented success or reap it — each from the new `/restore` page.
  - **Hard reaper**: the scratch host is purged of anything not owned by a running/held run, on startup and around every test.
  - New Settings tab to configure the restore server (API token + SSH key, target storages with disk-class labels, sandbox bridge/VLAN pool, management IP range), per-VM controls on the cluster page, and the `/restore` runs/held/host-capacity view.
- Guest IP collection in the production sync (best-effort, for auto-restore-enabled VMs; needs `VM.GuestAgent.Audit` on the cluster token).

### Fixed

- **Settings → Clusters layout**: removed the redundant outer card that boxed the whole cluster list in another card (box-in-a-box).

### Notes

- New dependency: `paramiko` (SSH to the scratch host). New DB tables `restore_runs`, `vm_network_interfaces` and additional `vm_policies` columns are created additively on startup.

## [v2.41.23] — 2026-10-23

### Changed

- **`fetch_origin` column in `backup_events`.** Each PBS event now records where it was fetched from: `'pbs'` (direct PBS API) or `'pve'` (PVE storage content API proxying a PBS storage). Dedup and cleanup are based on this definitive origin, not heuristics like size comparison. Migration 7 retroactively labels and removes existing PVE-via-PBS duplicates.

## [v2.41.22] — 2026-10-23

### Fixed

- **PVE-via-PBS duplicate events: correct root cause.** PVE's `ctime` and PBS's `backup-time` differ by 30+ minutes (VMs wait in a sequential job), so the 90–120 s dedup window never matched. PVE also reports the total chunk-reference size (~10x the real snapshot size), making it look like the VM uses terabytes. Fixed: (1) tag PVE-via-PBS events with `_from_pve` so the dedup function can distinguish them from direct-PBS events (both had `location`), (2) use hour-buckets instead of minute-buckets for matching, (3) migration 6 deletes existing inflated duplicates (size >5x within 2 hours).

## [v2.41.21] — 2026-10-23

### Fixed

- **Duplicate PBS events: keep the correct (smaller) size.** Migrations 3 and 4 deleted the row with the higher DB id — which was the direct-PBS event with the correct snapshot size. The PVE-via-PBS event (lower id, inserted first) carried the inflated chunk-reference size, so the wrong value survived. Migration 5 now keeps the row with the smaller `size_bytes` and widens the match window from 90 s to 120 s.

## [v2.41.20] — 2026-10-23

### Fixed

- **Duplicate backup events now physically deleted instead of marked as removed.** Migration 3 used `removed_at` to hide duplicates, but `removed_at` means "deleted by retention" — causing the sparkline to show false deletions and the history query to still count them. Migration 4 replaces this with a DELETE.

## [v2.41.19] — 2026-10-23

### Fixed

- **Duplicate backup events from PVE-via-PBS and direct PBS fetch.** PVE's storage content API and the direct PBS query both returned the same snapshots. When their timestamps differed by up to a minute (PVE uses `ctime`, PBS `backup-time`), the UPSERT created two rows instead of one — showing "2 Backups" on days that only had one, and sometimes inflated sizes (PVE can report the total referenced chunk size instead of the snapshot size). Events are now deduplicated before the DB sync; a migration marks existing duplicates as removed.

## [v2.41.18] — 2026-10-20

### Fixed

- **"Keine Backups in den letzten 30 Tagen" appeared after a failed API fetch.** When the history endpoint was unreachable (e.g. briefly after a deploy), the catch block showed the empty-state message instead of an error. Now it says "Verlauf konnte nicht geladen werden" / "Could not load history", and non-ok HTTP responses (502 etc.) are caught explicitly.

## [v2.41.17] — 2026-10-20

### Fixed

- **Architecture diagram uses the updated dark mode palette.** Surface colors (BG, panel, line) now match the deep-blue tones from v2.41.16's dark_surfaces preset.
- **Screenshot script improvements**: random CDP port avoids collisions, configurable color scheme parameter, better error handling.

## [v2.41.16] — 2026-10-19

### Fixed

- **A failed verify no longer stays red after a later backup verified OK.** Any failed verify in the last 7 days used to mark the VM critical, even when a newer backup had been verified successfully since. Now a failure counts only until a later backup verifies OK. A newer backup that is not verified yet does not clear it — it shares most chunks with the failed one — and the tooltip now says so ("No later backup verified yet").

## [v2.41.15] — 2026-10-18

### Fixed

- **Bootstrap scripts could not be downloaded** (`/bootstrap/proxmox-agent.sh`, `/bootstrap/pbs-agent.sh` answered 404) since v2.41.13, so no cluster or PBS could be added or re-bootstrapped. The cleanup that removed the unused connection-status endpoint took the two routes after it along. They are back, with a test.

## [v2.41.14] — 2026-10-18

### Security

- **The API accounts get far fewer rights.** On PBS the bootstrap script now grants the read-only role `Audit` instead of `Admin`. On PVE the custom role `BackupSentinelBackupList` (`Datastore.AllocateSpace`, `VM.Backup`) replaces `PVEDatastoreAdmin` on `/storage`, next to `PVEAuditor`: PVE lists backup volumes only with one of these two, and the new one can neither change the storage configuration nor delete VM disks or ISOs. A re-run of the bootstrap command takes the old roles back — run it once per cluster and once per PBS (see the Admin Guide).
- **PBS certificate fingerprint from the TLS connection** instead of PBS's certificates API, which needs `Sys.Modify`.

### Fixed

- **"Sync complete" dialog on the cluster page.** Its markup only existed on the settings page, so the cluster page reloaded without it.

### Changed

- **One parser for backup logs.** Sizes, start lines and archive lines of vzdump logs are read by one set of functions instead of two copies; units are accepted in any spelling.
- **One sync poll.** The cluster page used its own copy of the live-sync polling; it now uses the shared script, which also picks up a sync that is already running when the page loads.
- **Error messages in the chosen language:** invalid date, duplicate cluster name and an already registered cluster. Remaining German log messages are now English.
- Removed the unused connection-test helpers.

## [v2.41.13] — 2026-10-18

### Fixed

- **Restore tests "this month" counted the same month of earlier years** too; now only the current month of the current year.
- **Report archive showed "adhoc"** as the mode of reports made with "PDF snapshot"; they now say "manual" (older entries too).
- **Delete-cluster dialog** nested the cluster name in two bold tags.
- **Confirm dialog** had no background (it used colour variables that don't exist); it now uses the card colours.
- **PBS sync log** no longer starts with a raw "DEBUG:" line of PBS JSON.
- **Gotify description in the settings** now lists everything that is sent, not only syncs, critical backups and anomalies.

### Changed

- **Cleanup.** Removed the unused `/api/connection-status` endpoint, five unused texts, an unused PDF label and unused data on the overview. Manual and monthly reports are written by one shared function instead of two copies. The header links and toggles take their colours from the theme, so custom header colours reach them. The stylesheet lost about 90 lines of duplicate, dead and overridden rules and needless `!important`s and got tokens for pill radius and monospace font — the pages look the same, checked by pixel comparison.
- **Documentation brought in line with the code**, in German and English: CI/CD (webhook deploy, no SSH), the rights the bootstrap scripts really grant (PBS: Admin), the routes without login, all environment variables with their real defaults, the external Docker networks, which alerts go by Gotify and which by email, quiet hours, the notifications page, the report archive, appearance settings, theme and language, `backup.sh`, the Prometheus metrics and the dev setup. `.env.example` no longer suggests an invalid secret key.

## [v2.41.12] — 2026-10-18

### Fixed

- **Running backups no longer count as unencrypted.** While a backup runs, PBS has no manifest for it yet and lists its files without an encryption mode. That was read as "unencrypted", so every running backup lowered the encryption tile and raised the "unencrypted backups" warning and notification. A missing encryption mode now means "not known yet"; the state is filled in once the backup has finished.

## [v2.41.11] — 2026-10-18

### Changed

- **Documentation brought up to date.** README features list (topology diagram, live progress, log dialog, weekly report, Prometheus metrics); user guides in German and English (overview rows with sync symbols, KPI names, cluster page sync symbols and log dialog, replication progress per sync line); admin guides (version format). New screenshots of the overview and the cluster page in English and German, from neutral demo data. A new architecture diagram in both languages: sync worker and live progress against the PVE and PBS APIs, Prometheus, reports volume — no line crossing a box any more.
- **Reproducible doc assets:** `scripts/architecture_diagram.py` generates the diagram, `scripts/docs_demo_data.sql` and `scripts/docs_screenshot.mjs` produce the screenshots (see `docs/dev-local.md`).

## [v2.41.10] — 2026-10-18

### Changed

- **Settings page: coloured PVE and PBS symbols instead of dots,** as on the overview and the cluster page (same colours, tooltip with the last sync; a click opens the log).
- **Cluster page: each running replication's progress in its own sync line.** The progress rings sat side by side at the right of the datastore, without showing which sync they belong to. Each running sync line now starts with its own small ring, one under the other; "running since" is in the ring's tooltip instead of the line. Once a sync finishes, its line shows the tick and "just finished" again. Sync lines name the source namespace too ("← nas-b1/dresden").

## [v2.41.9] — 2026-10-17

### Fixed

- **Overview rows of different heights.** At about 1000 px, a cluster with a warning badge, a running backup and a running replication had no room for them next to its name: they wrapped onto three lines and that row grew (126–148 instead of 92 px), with the name moving down. The status badge ("ok", "2 Warnungen", "1 kritisch") is gone — the "kritisch" and "Warnungen" tiles show the same, highlighted — so only what is running right now stays next to the name. Short of room, those badges may also use the symbols' line; two lines still fit the tiles' height, and the name keeps its place.

## [v2.41.8] — 2026-10-17

### Changed

- **Cluster page: PVE symbol and name in one line.** In the diagram the cluster's box had its symbol above the name, while the PBS boxes have it in the name's line. It now matches them: same symbol size, gap, font size and weight.

## [v2.41.7] — 2026-10-17

### Changed

- **Cluster page: no "PVE" label next to the PVE symbol.** The cluster's box in the diagram (and the header when there is no diagram yet) showed "PVE" under the name although the coloured server symbol already says it.

## [v2.41.6] — 2026-10-17

### Changed

- **Logs open over the page.** A click on a sync symbol (cluster page, settings) or on a restore test's note used to show the log in a panel at the bottom of the page, to be scrolled to, selected by hand and closed with a button. It now opens in a dialog in the middle of the screen, scrolled to the end, with a copy symbol (copies the whole log; a tick confirms it) and ×; Esc or a click beside it closes it too. A running sync's live log still streams into it.

## [v2.41.5] — 2026-10-17

### Changed

- **Cluster page: coloured PVE and PBS symbols instead of green dots.** In the diagram the cluster's server symbol and each PBS's datastore symbol now show the sync state themselves, coloured as on the overview (green, amber, red; grey before a PBS's first sync); the separate dots are gone. The tooltip names the state and the last sync, and a click still opens the sync log. Overview and cluster page share one rule for the colours. The settings page keeps its dots.

## [v2.41.4] — 2026-10-17

### Changed

- **Overview key figures in one line.** "Restore-Test-Abdeckung" wrapped onto two lines at about 1000 px and made all four tiles taller (115 instead of 96 px). It now reads "Restore-Abdeckung" ("Restore coverage" in English), and the ring next to it is slightly smaller (48 instead of 56 px).

## [v2.41.3] — 2026-10-17

### Changed

- **Cluster rows on the overview as low as before v2.41.2.** Status, running backups and replications are back on the cluster name's line, in a column next to it; the sync symbols stay under the name. The key-figure tiles keep their own height again (92 px rows at 1920 px, as in v2.41.1).

## [v2.41.2] — 2026-10-17

### Changed

- **Cluster rows on the overview: name, sync symbols, current state.** The single green dot before the name is replaced by a line of small symbols under it: one for PVE and one per PBS, each coloured by how current its own sync is (green, amber, red; grey for a PBS not synced yet). A failed PBS sync is visible again on the overview — the cluster strip removed in v2.41.1 had shown it. One tooltip covers all symbols (PVE state and last successful sync, error state, each PBS's last sync). Status, running backups and replications follow in the third line. The key-figure tiles now fill the row's height, centred.

## [v2.41.1] — 2026-10-17

### Removed

- **The cluster strip at the top of the overview.** It listed each cluster with a status dot, which the cluster rows right below already show (name, sync dot with last sync and errors, warnings). The overview now starts with the key figures. Its CSS, texts and the helper that estimated failed syncs for it are gone too.

## [v2.41.0] — 2026-10-17

### Fixed

- **Progress of the wrong VM in long backup jobs.** The live progress read only the first 5,000 lines of a running job's task log. A job that backs up many VMs writes more than that, and then the running VM's start and progress lines were cut off: the badge could show a VM that had already finished. Now the log's line count is read and, when the log is long, only its end back to the running VM's "Starting Backup" line.

### Changed

- **Sizes, rates and durations without false precision.** One shared formatter (`app/services/human_format.py`) for the web pages, the VM history charts, the PDF report and the size-anomaly notification: the unit is scaled so the number stays below 1000, with one decimal below 10 and whole numbers above, in binary units like the Proxmox GUI. German uses a decimal comma, English a decimal point. The datastore tooltip read "5.466 GB von 38.929 GB belegt" and now reads "5,3 TiB von 38 TiB belegt"; throughput "43.6 MiB/s" becomes "44 MiB/s", and the running-backup banner shows "867 GiB von 1,6 TiB" instead of the raw log text. Durations from 10 hours on drop the minutes ("51 h" instead of "51 h 23 min"). Sizes used to be labelled "GB" although they were computed in GiB. Counts in English now use a comma as thousands separator. Exports, API fields and sort keys keep the raw values.
- **Live backup progress asks PVE much less.** Each refresh reads only the task-log lines written since the previous one (per running task, the running VM's section is kept in memory), instead of the whole log every 20 seconds. Nodes and tasks are asked in parallel over kept-alive connections, once each (no retries: the next poll asks again). One fetch per cluster now serves German and English viewers (labels are added per request), tabs that find the cache stale at the same moment wait for the same fetch, and the slow-backup check of each sync uses the same cache instead of its own fetch.

## [v2.40.7] — 2026-10-17

### Changed

- **The overview loads each thing once.** The per-VM query (five lookups per VM into the backup history) ran three times per page load — for the cluster summaries, the VM list and the restore-test coverage — and now runs once and is handed on. The cluster list was read twice, the sync state was read again per cluster, the node list once per cluster, and the encryption totals over all backups were counted a second time; all of this now comes from data already loaded. The weekly report shares its VM query the same way, and the cluster page reads its nodes once.
- **Indexes:** the restore tests per VM (looked up for every VM on each overview, and scanned on every VM delete) and the processed backup tasks per cluster are now indexed. Three indexes that duplicated a UNIQUE constraint's own index are dropped.

### Fixed

- **Running-backup labels in the wrong language.** The 2-second cache of the cluster page's status poll was shared by all viewers, so a German and an English tab could get each other's labels; it is now kept per language.

### Removed

- `scripts/monthly_report.py` and the code only it used (`build_monthly_report`, `write_monthly_report_pdf`, `list_vms`): nothing called the script any more, and its report no longer matched what the PDF writer expects. Monthly reports come from the reports page and the automatic run. Also removed: `get_setting` and a German-only notification label table, both only used by tests (now testing the live functions), and an unused CSS class; duplicate CSS rules merged (no visible change — computed styles of all ~2,800 elements on every page compared before and after).

## [v2.40.6] — 2026-10-17

### Removed

- **The Instrument Sans web font.** The page now uses the device's system font (San Francisco on macOS/iOS, Segoe UI on Windows, Roboto on Android). The two font files under `static/fonts/` are gone; nothing is downloaded, so the page no longer flickers and reflows when the font arrives after a reload. The brand wordmark is unchanged.

## [v2.40.5] — 2026-10-17

### Fixed

- **Arrowheads cut off by the boxes after a reload.** Since v2.40.3 the diagram's boxes are as wide as their content and the spare room goes to the arrows. On a fresh load the lines were drawn before the web font had arrived; with the real font the boxes grew and moved, but the diagram kept its size, so nothing triggered a redraw and the boxes covered the tips. The diagram now also redraws when a column changes size (at most once per frame) and once the fonts have loaded.
- **No empty room on the right of a PBS box with several datastores.** The datastores wrapped below each other but the box kept the width they would need side by side; they are now always listed one under the other, so the box fits them.

## [v2.40.4] — 2026-10-17

### Changed

- **Tighter, plainer look.** Radii and spacing came down one step, still one measure for everything: corners 10 px for cards, 6 px for everything inside them, 4 px for small tags (were 14/10/6); 12 px between any two boxes and from the header to the first card, 12 px inside cards, 10 px inside boxes (were 16/16/12). Spacings that were still written out (health bar, card lists, report and encryption-alert bodies, code blocks, bootstrap panel, page top) now use the same values.

## [v2.40.3] — 2026-10-17

### Changed

- **The same spacing everywhere, as seen, not just as set.** v2.40.2 unified the values in the stylesheet, but on screen the room still differed: key-figure tiles 8 px apart, running tiles 10 px, cards 16 px; diagram boxes stretched to their column with their content centred (about 140 px of empty border in one box, 20 px in the next); running tiles centred like buttons. Now every gap between two boxes is 16 px (cards, tiles, diagram boxes, running tiles), every box has 12 px inside on all four sides, and cards 16 px. Diagram boxes are as wide as their content; the spare room goes evenly to the arrows, and content sits centred vertically so the room above equals the room below. Key-figure tiles are all as wide as the widest.
- The problem filter is now called **"Probleme (n)"** instead of "Nur Probleme (n)" ("Problems" in English).

### Fixed

- **Nothing runs over on phones any more** (checked at 320 and 375 px on every page): the reports page was 544 px wide — its tiles and status columns now wrap and the archive shows one card per report; in the settings, the cluster box and the PBS boxes grew past the card (a fieldset is as wide as its content by default, the namespace field was fixed at 14 rem); in the VM cards the 30-day bars ran past the card edge (the oldest days now drop off the left), the status icon was squeezed to nothing, the first line was indented differently and the zebra tint sat inside the card's padding; key-figure tiles switch to two per row when three labels do not fit; a running sync's ring moves below its text instead of covering it.
- On the reports page the "automatisch" pill no longer covers the PDF button in the archive.

## [v2.40.2] — 2026-10-17

### Changed

- **One measure for all boxes.** Corners and inner spacing were set box by box (nine radii from 1 to 24 px, paddings like 14/16, 8/10, 10/14, 8/12/10). They now follow three radii and one spacing grid, defined once in `:root`: 14 px for cards and dialogs, 10 px for everything inside a card (key-figure tiles, diagram boxes, fields, buttons, filters), 6 px for small tags and header buttons; status pills stay round. Cards have 16 px inside on all sides, boxes inside them 10/12 px, the cluster header 16 px between key figures and diagram. Borders are 1 px in the line colour everywhere; only a state (warning, unregistered PBS) colours or dashes them.

## [v2.40.1] — 2026-10-17

### Fixed

- **Animations no longer jump back every 30 s.** The live refresh rebuilt the diagram and the running tiles, and every animation in them started over from zero. All endless animations (light streak, moving blocks, rings, row sweep) now stand where the wall clock says — time modulo their period, like the brand glow already did — so a refresh, a new running row or a page reload continues them seamlessly.

## [v2.40.0] — 2026-10-17

### Added

- **Replications that start or end are noticed live.** Until now a running PBS sync job only showed after Sentinel's next own sync (hourly). The cluster page now asks the PBS behind its diagram every 30 s for their sync jobs (at most every 30 s per PBS, shared by all viewers); when one started or ended, the jobs are stored, the diagram is rebuilt and the page redraws. The overview triggers the same check in the background and shows it from the next load.

### Changed

- **No more listing through PVE of what is read straight from the PBS.** For a PBS storage whose PBS is registered for the cluster, sees the datastore and reads its namespace, PVE is no longer asked for the same snapshots — PVE passing that list on took up to 8 s, the direct read 0.3 s. If a PBS cannot be read in a sync, its snapshots are kept as they are instead of being marked removed.
- Live checks (running sync progress, sync jobs) no longer wait for retries: they are asked again 30 s later anyway.

## [v2.39.2] — 2026-10-17

### Changed

- **Connections to PVE and PBS are kept open (keep-alive):** each sync thread reuses one connection per server instead of opening a new one — with name lookup and TLS handshake — for every API call. The live logs showed single calls hanging 2–5 s at random while the same call otherwise takes 0.1 s, typical for connection setup; this now happens at most once per server and sync. A connection the server has closed in the meantime is reopened at once, without waiting.

## [v2.39.1] — 2026-10-17

### Fixed

- **The light streak now runs on into the arrowhead** instead of stopping where the pipe ends; it stays inside the shape of pipe and head.

## [v2.39.0] — 2026-10-17

### Changed

- **Running pipes in the diagram move like a running VM row:** instead of data packets (dots) a soft light streak runs through the pipe, brightest in the middle and fading to both sides, also round corners and along thin lanes. On a replication it lights only the blocks, which keep moving; the gaps stay dark. Off with reduced motion.

## [v2.38.2] — 2026-10-17

### Fixed

- **Monthly report could not be written** ("Permission denied" on `/reports`): the app runs as an unprivileged user in the container, but the mounted host directories belonged to root. `deploy.sh` now hands `data/` and `reports/` to that user on every deploy, with UID/GID taken from the freshly built image; without root rights it warns instead of failing the deploy.

## [v2.38.1] — 2026-10-17

### Fixed

- **Sync several seconds faster per cluster:** calls whose failure is expected no longer wait for retries. PVE 9 answers the old HA-groups call with HTTP 500 — it was retried twice (1.5 s + 3 s) on every cluster; now groups are only asked on PVE without HA rules, once. Reading a storage's backups starts on a node where the storage is active, and a node that cannot answer ("storage … is not available on node") is skipped at once for the next one instead of being retried. Measured on the live log: 4.5 s per cluster, 9 s on pve-hamburg.

## [v2.38.0] — 2026-10-17

### Added

- **Warning for overdue restore tests** (Gotify), switchable in the notification settings and off by default. Each sync reports guests whose last restore test is older than their interval — once per guest and day, with the days overdue. Guests never tested ("offen") and guests gone from PVE raise none. The warning existed but was never sent.

## [v2.37.2] — 2026-10-17

### Added

- **Sync log shows where the time goes:** a "Zeiten:" line after the duration lists every step, slowest first — PVE inventory, PBS matching (DNS/TLS), per PBS certificates, backups, usage and sync jobs, task logs, running-backup check, database, diagram and checks.

## [v2.37.1] — 2026-10-17

### Changed

- **Saving backup events during a sync is about 11× faster** (12,000 events: 1.4 s → 0.13 s): one batch instead of a database round trip per snapshot, and removed backups are marked in one statement. Same merge rules as before.

### Removed

- Dead code: unused database helpers (`upsert_backup_events`, `list_all_available_backup_events`), old PVE date parsing, legacy `proxmox_get_*` aliases, unused models and types, the unused `DATA_DIR` setting, 16 unused translations per language and 17 unused CSS classes (about 340 lines).

## [v2.37.0] — 2026-10-17

### Changed

- **Running badges on the dashboard are shorter:** "4 Backups", "2 Replikationen" — the turning spinner already says they run (the full wording stays for screen readers).
- **A running backup moves in its VM row,** not only as a tinted bar: a ring turns around the guest icon and a light streak runs along the filled part of the bar (the whole row while the percentage is unknown). Off with reduced motion.

### Fixed

- **Cluster names on the dashboard no longer break over several lines** next to many badges; the badges move to the next line, and the stat tiles stay in one row.

## [v2.36.0] — 2026-10-17

### Changed

- **"Sync · n VMs" counts only current copies.** Before, every guest with any backup in the copy counted — also one whose last copy is months old because the sync no longer brings it (e.g. 103 on pbs-berlin, last copied in January), so the diagram looked fine while the protection column said "PBS ×1". Current means as in the protection column (7 days, 9 for weekly sync jobs). Guests with only older copies follow in yellow as "n veraltet"; the tooltip lists each with the date of its latest copy.

## [v2.35.1] — 2026-10-17

### Fixed

- **Offsite copies in sync target namespaces were still not seen** (e.g. `dresden` on pbs-berlin: only an old snapshot from the root namespace counted, so "PBS ×1"). The namespaces to read were taken from the stored diagram, which a version before v2.35.0 had saved without the target connection — so they were skipped. They are now worked out from the current sync jobs at every sync. This, not the copy age, was the cause of the v2.35.0 report.

## [v2.35.0] — 2026-10-17

### Fixed

- **Weekly offsite copies dropped out of the protection count** ("PBS ×1" although the guest has an offsite copy, while "Sync · n VMs" counted it). A copy counted only if its latest backup was at most 7 days old — a weekly sync job's copy is up to about 8 days old before the next run. The window now follows the sync jobs feeding a server: 9 days for weekly jobs, 7 otherwise.

### Added

- **Protection tooltip lists every server with its latest copy**, marking too old ones as "älter als n Tage, zählt nicht".
- **Target namespaces of sync jobs are read automatically.** When a sync job copies this cluster's backups into a namespace on one of its PBS (e.g. `dresden` on pbs-berlin), the PBS read covers that namespace too — no namespace setting needed, and other clusters' namespaces stay out (taken from the diagram, i.e. only namespaces fed from this cluster's own datastores).

## [v2.34.0] — 2026-10-17

### Changed

- **Overview: sync status as a dot instead of a text line.** Before each cluster name a dot shows how current its data is — green: the last sync succeeded and is at most two sync intervals old (one missed run is fine); yellow: older, or the latest attempt failed; red: no successful sync for over 24 hours (as the overdue notice), or never. The last successful sync and "error since" are in the tooltip; the "Letzter erfolgreicher Sync" line is gone, so the cluster cards are lower.

## [v2.33.0] — 2026-10-17

### Added

- **"Sync · n VMs" next to "PVE · n VMs".** A datastore that sync jobs copy into shows how many guests of this cluster actually have backups lying there — taken from where the sync found each backup (PVE storage contents and direct PBS reads), not from what the sync jobs are configured to copy — minus the guests whose PVE backup jobs write there directly. Shown in the replication colour; the tooltip explains it.

## [v2.32.0] — 2026-10-17

### Added

- **Templates are marked** with a quiet, greyed-out "TPL" next to the name in the VM table (tooltip: template, does not run, used for cloning). Read from PVE's cluster resources on every sync (`vms.is_template`).

## [v2.31.2] — 2026-10-17

### Fixed

- **HA state in the language of the interface** ("Zustand: gestartet" instead of "started"). All states PVE HA reports are translated (started, starting, stopped, stopping, request_stop, disabled, ignored, migrate, relocate, recovery, fence, freeze, error); an unknown one is shown as PVE names it.

## [v2.31.1] — 2026-10-17

### Fixed

- **"PVE · n VMs" counted pulled copies as direct backups.** The count came from the backups found on each PVE storage — but PVE lists the whole datastore, including the snapshots a PBS sync job pulls in. Now it comes from PVE's backup jobs: each enabled job's target storage and its guest selection (VMIDs/ranges, all minus excludes, pool, limited to a node). Stored per guest (`vms.backup_storages`).
- A PBS storage configured in PVE but used by no backup job no longer gets a "PVE backs up here" line — it only holds copies. (Before the first sync with job data, every configured storage still counts.)
- The PVE line that lights up for a running backup is likewise the one its backup jobs write to, not every storage holding a copy.

## [v2.31.0] — 2026-10-17

### Added

- **HA guests are marked** with a small blue "HA" next to the name in the VM table. It is outlined when the guest may only run on certain nodes (or never on some); the tooltip shows the HA state and the nodes, e.g. "Darf nur laufen auf: pve1 (2), pve2" (number = priority), "Bevorzugt auf: …", "Darf nie laufen auf: …" or "Darf auf allen Nodes laufen".
- Read on every sync from `/cluster/ha/resources` plus the node-affinity rules (`/cluster/ha/rules`, PVE 9: nodes with priority, strict, positive/negative, disabled rules ignored) or, on older PVE, the guest's HA group (`/cluster/ha/groups`, "restricted" = only these nodes). Stored per guest (`vms.ha`); if the HA config cannot be read, the last known state is kept.

## [v2.30.1] — 2026-10-17

### Changed

- **QDevice as a small "+Q"** next to the node count, muted like the label, with state and QNetd host on hover. The label stays "Nodes", so a cluster's tiles keep the same width as everywhere else ("Nodes + QDevice" widened the tile and shifted the row).

## [v2.30.0] — 2026-10-17

### Added

- **Quorum device in the nodes tile.** On the overview and the cluster page, a cluster with a corosync quorum device shows "Nodes + QDevice"; the tooltip names its state and QNetd host, and the tile turns yellow when the QDevice is not connected. Read on every sync from PVE's `GET /cluster/config/qdevice` (`Sys.Audit`, part of the bootstrap's `PVEAuditor` role) and stored with the cluster (`clusters.qdevice`); if it cannot be read, the last known state is kept.

## [v2.29.2] — 2026-10-17

### Changed

- **Live sync progress reads only the end of the task log** (last 200 lines) instead of up to 100 000 lines on every 30-second poll; whether the task still runs comes from PBS's own test-status ("active"), with the "TASK OK/ERROR" end marker as fallback for older PBS. Behaviour checked against the PBS source (`read_task_log`).
- **Internal cleanup, no visible change:**
  - Live sync progress lives in its own service (`app/services/sync_progress.py`); the overview no longer imports from the cluster page's routes.
  - Sync progress is no longer fetched during the background sync or stored (column `pbs_sync_jobs.running_percent` dropped) — the pages only ever show live values.
  - One query for the guests' recent backup storages; the per-storage guest count is derived from it.
  - `running_backups_for_clusters` renamed `cached_running_backups` (it only reads the cache).
  - `static/js/topology.js` split into clear steps (fit layout, measure, bundle per box pair, choose lanes, route, render); no recursion on lane changes.
  - Dead CSS of the removed sync text rows and status dots deleted.

## [v2.29.1] — 2026-10-17

### Fixed

- **Seam between pipe and arrowhead.** Line and head were dimmed separately, so where they meet the transparency added up to a visible edge; dimming and colour now apply to each connection as a whole.
- **Over-long arrows.** Gaps stay compact (88–130 px) and spare room goes to the boxes again; with many columns the gaps narrow step by step until the diagram fits, instead of overflowing.
- **The line around the boxes overlapped the broad pipe.** It now leaves and enters well clear of the pipe and its arrowhead.

## [v2.29.0] — 2026-10-17

### Changed

- **Replication diagram as pipes.** Direct connections are three times as broad (24 px) with a matching filled arrowhead; replications are pipes of blocks; lines running the long way around stay thin (5 px). At rest pipes are dimmed and still.
- **New animation, only while data moves.** A running backup's or sync's pipe lights up, light data packets flow through it, a light streak sweeps along it every couple of seconds, and a replication's blocks move like a conveyor. Replaces the moving arrowheads.
- **Layout:** boxes keep their natural width and all spare room goes into the gaps (at least 88 px), so pipes are as long as the card allows; with many columns, name and sync rows wrap instead of the diagram overflowing.

## [v2.28.1] — 2026-10-17

### Added

- **"Replikation läuft" on the overview.** Next to "N Backups laufen", a cluster card shows when a PBS sync job is copying into the cluster's datastores right now ("2 Replikationen laufen" for several); the tooltip names source and target. Read from the precomputed diagram, so the overview stays fast; a sync the cluster page has already seen finish is left out.

## [v2.28.0] — 2026-10-17

### Changed

- **Bolder, calmer replication lines.** Lines are much thicker (8 px) and end in a filled arrowhead; lines running the long way around stay clearly thinner (5 px, 3 px for side targets of very few guests). Column gaps grew (56–96 px) so the lines have room.
- **Movement only while data moves.** Lines are still unless a backup or sync runs right now; then the line pulses blue, filled arrows run along it and dashed lines flow. The always-on chevrons are gone.
- On phones, boxes and datastore name rows may wrap so the diagram never gets wider than the screen.

## [v2.27.4] — 2026-10-17

### Fixed

- **A failed backup was still shown as running** ("Backup läuft" without percentage). While a backup runs, the sync stores an in-progress placeholder; a successful backup replaces it, but a failed one left it standing until a cleanup marked it failed after 6 hours.
  - Complete live data from PVE now decides what is running, on page load and in the 30-second refresh; placeholders only count when PVE could not be asked.
  - A failed run in the vzdump task log ("ERROR: Backup of VM 129 failed") marks its placeholder as failed right away, instead of being ignored.

## [v2.27.3] — 2026-10-16

### Changed

- **Datastores inside a box are sorted alphabetically** (naturally: volume1, volume2, volume10) instead of by guest count; the sync lines under a datastore likewise. The order of the boxes still follows the data flow so lines do not cross.

## [v2.27.2] — 2026-10-16

### Fixed

- **Sync progress jumped after loading** (e.g. 47 % → 59 %). The page showed the progress stored with the precomputed diagram at the last background sync — up to an hour old — until the live poll answered. Now the page shows only a live value (at most 2 minutes old from the cache); without one the ring turns without a number and the page asks for the live value right away.

## [v2.27.1] — 2026-10-16

### Fixed

- **A line skipping a column could disappear behind the middle box.** Whether it ran above or below the boxes depended on the middle of the whole diagram, which moves once lane space is reserved; on the second pass the line went "below" without room there. Now the choice depends only on where the target box sits in its column, and lanes are placed just outside all boxes. Such lines also leave and enter slightly off-centre, so they no longer merge with the straight line between neighbours.

## [v2.27.0] — 2026-10-16

### Changed

- **One straight line per pair of boxes.** However many datastores or jobs lie between two boxes, they are joined by exactly one horizontal connection through the height both boxes share; it carries the most telling state of its jobs (running › failed › warning › OK). Lines skipping a column run above the boxes, or below them when the target sits in the lower half, so they cross no other line.
- **Dashed lines move with their arrows** — the dashes travel along the line at the arrows' speed instead of arrows sliding over a still line.
- **Running sync progress as a ring.** A sync writing into a datastore right now shows the same turning blue ring as a running backup, with its percentage (live every 30 s); the line next to it just says "läuft seit 22:15".
- Columns never get narrower than names that must not wrap; a long sync source wraps after "server/" instead of being cut off.

## [v2.26.1] — 2026-10-16

### Changed

- **Running-backup rings turn.** The whole ring now rotates slowly (one turn in 8 s) and pulses more clearly; the gentle fade alone was hardly visible on the dark ring, and not at all at a few percent. Now even a 4 % arc visibly travels around. The percentage stays upright.

## [v2.26.0] — 2026-10-16

### Added

- **Running syncs are recognised** — while a sync job runs, PBS reports only its task UPID, so the diagram showed "nie" and a still line. Now it shows "⟳ 45 % · läuft seit 22:47": the start comes from the UPID, the progress from the task log ("percentage done"), refreshed live every 30 s on the cluster page; when the task ends, the line calms down ("gerade fertig").
- **Data moving right now stands out**: a running sync's line and the PVE line a running backup writes to (the guest's recent backup storage) turn thick, blue and pulsing, with more and faster arrows. Updated live with the backup progress.

### Fixed

- **Running-backup rings did not visibly pulse** and were green instead of blue: the generic ring rule overrode them and drew a static ring under the pulsing one.
- Ring in the diagram could be squeezed into an oval; server and cluster names could wrap at a hyphen. The PVE tag sits in the datastore's name row and "voll ca." is left out when the warning triangle already shows it, so boxes stay low.

## [v2.25.3] — 2026-10-16

### Changed

- **Running-backup rings pulse gently** — the whole ring, done and open part alike, fades in and out every few seconds, so a backup at 3 % shows movement as clearly as one at 90 %. Replaces the stripes on the filled arc, which were invisible at low percentages. The percentage stays steady; a ring without percentage also turns slowly.

## [v2.25.2] — 2026-10-16

### Added

- **Warning triangle for datastores filling up.** In the replication diagram, a datastore the PBS expects to be full within 30 days gets a warning triangle next to its name — yellow, red from 14 days on — with days and date in the tooltip. The days are computed against the current date on every page view, not when the diagram was built.

## [v2.25.1] — 2026-10-16

### Changed

- **VMID in the running-backup tiles** is smaller, regular weight and set apart from the name, so it does not read as part of it.

## [v2.25.0] — 2026-10-16

### Changed

- **Moving arrows in the replication diagram.** Chevrons travel along every line in the direction of the data — fast on the lines from PVE, clearly slower on the dashed replication lines; failed or never-run syncs stand still. Lines are thicker and the gaps between columns wider (adapting to the window width) so the movement reads. Respects "reduce motion".
- **Running backups without a frame or heading.** The tiles stand on their own; the "N Backups laufen" heading is gone (kept for screen readers). Stripes travel calmly along the filled arc of each progress ring so a running backup is visibly moving; a ring without percentage turns slowly (6 s per turn instead of 1.2 s).
- **"langsam, sonst 40 min"** instead of "langsamer als üblich (sonst ~40 min)", on one line.
- Datastore names and the PVE tag in the diagram are never shortened any more; only sync lines may wrap.

## [v2.24.2] — 2026-10-16

### Changed

- **Replication diagram without a box around it.** The frame and background around the diagram are gone; its boxes look like the key-figure tiles (Nodes, VMs, …) and sit directly on the cluster card, in light and dark mode.

## [v2.24.1] — 2026-10-16

### Changed

- **Compact replication diagram.** Datastores are laid out side by side — ring left, name, PVE guests and sync lines right — instead of text stacked under the ring. All boxes share one height (the tallest box), columns are centred vertically and boxes fill their column's width, so the diagram has no empty half and no stretched boxes. A source on the same PBS is named by its datastore only ("← nas-b1"); long names are shortened only when space runs out. Space for lines above or below the boxes is reserved only when such lines exist.

## [v2.24.0] — 2026-10-16

### Changed

- **Cluster page loads fast.** It no longer waits for PVE to list running backups (task lists and logs of every node, often seconds): it shows what is cached and the page fetches live progress right after loading. The overview no longer waits up to 6 s either. The replication diagram is precomputed at the end of every sync (and after PBS settings change) and stored in `cluster_topology`; the page reads one row.
- **Cluster header without the sync text lines.** The sync status is a dot in the diagram — in the cluster box for PVE and in each PBS box's header — with the time in the tooltip and the sync log on click. Name and key-figure tiles share one row; PBS without a box in the diagram keep a dot under the name.
- **Diagram uses the full width.** Columns share the card width, lines skipping or going back run through the middle of the gaps between columns.
- **Running backups as tiles** with a progress ring (spinning without a percentage), data written, expected finish and throughput, instead of a list with bars.
- **Throughput without decimals** ("188 MiB/s"; one decimal only below 10) and with arrows instead of words: ↓ read, ↑ write, ⇅ when both are equal.

## [v2.23.0] — 2026-10-16

### Added

- **Aliases per PBS connection** (Settings → Cluster, next to "Namespace"): other host names or IPs under which PVE or a sync remote knows this PBS, separated by commas. Needed when Backup Sentinel cannot recognise the PBS by itself — e.g. PVE uses `pbs-dresden` in a backup network Backup Sentinel cannot reach, while the PBS is registered as `mgm-pbs-dresden`. Aliases count for the replication diagram (one box instead of two) and for counting backup copies, right away and without a sync. The namespace form route is now `/clusters/{slug}/pbs/{id}/settings` and saves both fields.

## [v2.22.3] — 2026-10-16

### Fixed

- **A PBS known under two names appeared twice** (e.g. registered as `mgm-pbs-dresden`, configured in PVE as `pbs-dresden`). Backup Sentinel now recognises a PBS by its certificate:
  - On every sync it asks each registered PBS for the fingerprints of the certificates it serves (`/nodes/localhost/certificates/info`), so a PBS registered without fingerprint is still known by it.
  - A PVE storage or sync remote that names no fingerprint (e.g. ACME certificate) is asked for its certificate over TLS (port 8007, 3 s timeout, once per host and sync).
  - The registered PBS behind each PVE storage and sync remote is resolved at sync time (fingerprint, name, DNS, certificate) and stored, instead of being guessed without DNS on every page view.
  - This also merges such aliases when counting backup copies (×2).

## [v2.22.2] — 2026-10-16

### Changed

- **Clearer replication diagram.**
  - Datastores are placed by the **longest** path from the cluster: a store that is both a (side) backup target and a replica now stands behind its source, so the main flow reads left to right (e.g. PVE → pbs-hamburg → pull copy on pbs-berlin).
  - Direct PVE targets show how many guests backed up there in the last 7 days ("PVE · 1 VM"); a target used by at most a quarter of the main target's guests (such as the PBS VM backing up to another PBS) is drawn thin.
  - Lines only run between columns: neighbours are joined directly, lines skipping a column use a lane above the boxes, lines back to an earlier column (mutual backup) a lane below; on phones a lane at the side. No line runs behind a box any more.
  - Within a column, datastores follow the order of their sources to avoid crossings.
  - The diagram spans the full width of the cluster card; labels under the rings are one line each (last run, source) and shortened if needed.
  - Datastores of a PBS that takes part in the flow but are not involved themselves are no longer shown.

## [v2.22.1] — 2026-10-16

### Fixed

- **PBS shown twice in the replication diagram.** A PBS registered for several clusters — e.g. once with and once without certificate fingerprint — counted as two servers, so its datastores and replicas appeared twice. Connections sharing a fingerprint, name or API host are now one server, and a sync job read through several connections is one edge.

## [v2.22.0] — 2026-10-16

### Added

- **Backup targets and replication diagram** on the cluster page, right below the key-figure tiles. It shows where the backups go: from the cluster (PVE) to the datastores PVE backs up to directly, and on through the PBS **sync jobs** (pull, push and local) to their copies. Every datastore is a ring with its usage and, when filling up, "voll ca. MM/JJ". Replication lines are dashed and coloured by the last run (OK, warnings, failed, never run); each copy names its source and last run, the tooltip adds schedule, namespaces and next run. The role belongs to the edge, not the server: one PBS can be primary target for one datastore and hold a copy in another, and two PBS backing up each other get arrows both ways. Copies are followed per namespace, so a datastore holding several clusters' copies only shows this cluster's. Unregistered PBS (remote config only) are drawn dashed without usage. Replaces the datastore chips under the PBS sync lines.
- New sync data: the PBS storages of the PVE config (`pve_pbs_targets`) and the sync jobs and remotes of every PBS (`pbs_sync_jobs`, from `/admin/sync` and `/config/remote`). Missing rights for these only add a line to the PBS sync log; the sync stays green.
- **Guest type icons** in the VM table: a monitor for VMs and a box for containers replace the status dot, in the status colour (new column `vms.guest_type`).

## [v2.21.1] — 2026-10-13

### Fixed

- **"Full on" dates in the past.** PBS extrapolates the last month's datastore usage linearly; when usage shrinks (prune/GC), the 100 % crossing lies in the past and PBS still reports it. Backup Sentinel showed it ("voll ca. 16.04.26") and treated it as "full within 14 days": the datastore turned critical and could trigger a "datastore full" notification at e.g. 75 %. A full date that is not in the future now means "not filling up" — no date shown, status from usage alone. Already stored values are hidden right away.

## [v2.21.0] — 2026-10-13

### Added

- **Namespace per PBS connection.** A PBS connection of a cluster can be limited to one namespace (Settings → Cluster, field "Namespace"; or `--namespace NS` in the PBS bootstrap). The direct PBS sync then reads that namespace and its child namespaces instead of only the root. This makes copies from a **pull sync** into a namespace on another PBS count as an additional copy (×2), without registering that PBS as a storage in PVE. Empty keeps the old behaviour (root only), so other clusters' guests with the same VMIDs in other namespaces are never mixed in. A bootstrap re-run without `--namespace` keeps the configured namespace.

## [v2.20.1] — 2026-10-12

### Changed

- **Compact weekly report header.** One row instead of three: brand logo and wordmark on the left, "Wochenbericht" with the week and period below it on the right (both lines left-aligned to each other). On phones the title moves below the logos.

## [v2.20.0] — 2026-10-12

### Added

- **Per-cluster breakdown in the weekly report**: one line per cluster with VMs, nodes and encryption, and chips for what needs attention — critical, warnings, failed backups of the week, due restore tests, a failing sync — or "ok". The figures match the dashboard's cluster cards.
- **Brand logo and wordmark in the weekly report header**, as in the web header. The logo (`BSENTINEL_BRAND_LOGO_LIGHT_URL`) is converted from SVG to PNG and, like the wordmark, embedded in the email (cid:), because many mail clients block remote images and don't render SVG. New dependency: `resvg-py` (prebuilt wheels, no system libraries). `scripts/render_email_wordmark.py` regenerates the wordmark image.

### Changed

- The weekly report's key-figure tiles have equal heights when a label wraps.
- **Weekly report preview** is a button next to "Test-E-Mail senden" instead of a small link.

## [v2.19.0] — 2026-10-12

### Changed

- **Settings in tabs.** The settings page was one long column. It now has four tabs: *Cluster* (cluster overview with PBS connections first, then new cluster, governance and the sync log), *Benachrichtigungen*, *Erscheinungsbild* and *Änderungsprotokoll*. The active tab is the URL hash (`#cluster`, `#benachrichtigungen`, `#appearance`, `#audit`), so the redirects after saving land on the right tab and links can point to one; arrow keys switch tabs. Without JavaScript all sections stay visible as before.

## [v2.18.0] — 2026-10-12

### Changed

- **The weekly report is a designed HTML email.** Instead of plain text it now shows the week's verdict ("Alles im grünen Bereich" / "N Punkte brauchen Aufmerksamkeit"), key figures as tiles (VMs, critical, warnings, failed backups), the problems as sections with coloured status chips (backups, verifies, nearly full datastores with a fill bar and the estimated full date), then as information the week's full runs and VMs with a single backup location, the restore-test status and a button to open Backup Sentinel. VM names link to their cluster when `APP_URL` is set. Header colours follow the installation's theme. The layout uses tables and inline styles so Outlook, Gmail and Apple Mail render it alike, and stacks on phones. A plain-text part stays in the same email for clients without HTML.
- **Full runs no longer count as problems** in the weekly report: they are listed as information (slower, not an error), so "all good" can still appear.

### Added

- **Preview** next to the weekly report switch (Settings → Notifications) shows the report as it would be sent now.

## [v2.17.0] — 2026-10-12

### Changed

- **Single backup location is shown as information.** Since v2.16.0 a single location was no longer a warning, but the status dot was green like a VM with several locations. There is now an *info* level: everything fine but only one backup location gives a blue status dot (tooltip "ok, nur ein Backup-Standort"); green means fine with at least two locations. Warnings and critical states still take precedence. Such VMs stay out of "Only problems".
- **Weekly report** lists VMs with a single backup location again (dropped by mistake in v2.16.0), now as information after the problem sections: they do not count as problems, so "all good" can still appear.

## [v2.16.2] — 2026-10-12

### Fixed

- **Almost every backup of a VM with a TPM showed as a full run** (orange bar). PVE attaches the TPM state as an extra drive for the backup, so its dirty bitmap is "created new" on every run, and that one line marked the whole backup as full although the data disks ran incrementally. Bitmap lines of `tpmstate*` and `efidisk*` are now ignored; a backup is a full run only if a data disk's bitmap was invalid or new. A migration clears the stored flags and the next sync reads the vzdump logs of the last 31 days again (as far as PVE still keeps them).
- Markers of processed vzdump tasks were dropped after 14 days although tasks are read for 31 days, so older logs would have been fetched again. They are now kept for 35 days.

### Added

- **Legend under the VM history charts**, for the bar kinds that occur: backup, dirty bitmap not usable (whole disk read), deleted, failed.

## [v2.16.1] — 2026-10-12

### Changed

- **Dark mode between navy and grey.** Since v2.15.1 the dark surfaces were near-black greys (saturation capped at 14 %); before that, a saturated navy. They now sit in between: the primary's hue with up to 32 % saturation and slightly lighter surfaces, for a dark-blue primary page `#131325` and panel `#1b1b34`.
- **No neon yellow in dark mode.** Active filters, the sync button and primary buttons used the accent `#ffff00` unchanged on dark surfaces. In dark mode the accent is now lighter and less saturated (e.g. `#e8e87d` for a neon yellow). The warning amber is calmer as well (`#dfb97f`).

## [v2.16.0] — 2026-10-12

### Changed

- **A single backup target is no longer a warning.** VMs whose backups sit on exactly one PBS showed a yellow status dot and a yellow "PBS ×1" pill and counted as a problem, although many setups have one PBS by design. One verified target now keeps the status dot green; the pill is blue ("fine, just no second copy") and the VM no longer appears under "Only problems" or in the weekly report. Two or more targets stay green.
- **Expanding a VM row is visible.** A ▶ before each VM name shows the row can be opened and turns when it is. The opened details have a **Collapse** button, and a click on free space in the details closes them as well (clicks on chart bars still only show their tooltip).

### Fixed

- **Duration, throughput and reuse only for the last few days.** These values come from the vzdump task logs, which were read for tasks of the last 4 days only, so older bars of the 30-day charts stayed empty. Task logs of the last 31 days are now read; already processed tasks are skipped, so the first sync after the update fetches the older logs once (as far as PVE still keeps them).

## [v2.15.3] — 2026-10-12

### Fixed

- **VM detail charts overflowed** for VMs backed up several times a day (e.g. hourly): every single backup got its own bar, so 30 days became hundreds of bars that ran far past the four chart columns. The charts now show one bar per backup day, like the 30-day sparkline in the table: the day's latest successful backup, coloured ok / deleted / failed. The tooltip names how many backups ran that day.

## [v2.15.2] — 2026-10-11

### Changed

- **Copies tooltip:** one server per line, with a correct singular or plural ("auf 1 Server" / "auf 2 Servern") instead of "Server(n)". Servers are shown by their short host name (`pbs-berlin` instead of `pbs-berlin.int.example.com`). The stray empty line that appeared when a VM had no copy information is gone.
- "VM(s) mit unverschlüsselten Backups" now uses a correct singular or plural as well.

### Fixed

- **Tooltips were clipped** inside the VM table (e.g. on the first row in windows under 1200 px). Tooltips are now one floating element on the page. It sits above the element, flips below it when there is no room, and stays inside the window horizontally.

## [v2.15.1] — 2026-10-11

### Changed

- **Calmer dark mode.** Dark surfaces (page, panels, header, chips, lines, buttons) were mixes of the primary colour with black, so a saturated dark-blue primary produced a navy page. They are now near-neutral greys that only carry the primary's hue: fixed lightness, saturation capped at 14 %, for example page `#101016` and panel `#191921`. Text greys are desaturated as well. This applies to every preset and custom primary. Status colours, accent and the running-backup blue are unchanged.

## [v2.15.0] — 2026-10-11

### Changed

- **Redesigned VM table on the cluster page.** Striped rows with a hover highlight, and one status dot per VM (green / yellow / red = worst of backup age, second copy and verify; hollow = deleted VM) with the reasons in its tooltip. The VM name is bold and node and VMID are muted. Column order: status, VM, node, VMID, last backup, 30 days, protection, restore test.
- **"Protection" column** replaces the backup cell's four badges and dropdown with one pill: source, server count and verify state (e.g. `PBS ×2 ✓`). It is only outlined when all is well and coloured on warning or error.
- **Restore test column states one fact:** "fällig in N T", "offen", "N T überfällig" or "–" (no test required). Sortable by urgency.
- **Settings moved to the row details.** Backup frequency and restore interval are now set in the details that open when you click a row (reopened automatically after saving). A non-daily frequency still shows as a small `w` / `–` next to the VM name.
- **30-day bars keep their width** (4 px + 2 px gap). When the table gets too wide, the chart shows fewer days instead of shrinking the bars into a barcode, and the header states how many ("22 Tage").

### Fixed

- **The same PBS was counted twice as a second copy** when PVE knew it under its own storage name (`pbs-berlin.nas-b1`) without a matching fingerprint (e.g. an ACME certificate) or by IP. PVE storages are now matched to the registered PBS connection by fingerprint (any notation), host name, short name or resolved IP. Unregistered PBS are grouped by fingerprint and named by host. The copies tooltip lists server names instead of storage names. Takes effect with the next sync.

## [v2.14.0] — 2026-10-11

### Added

- **Weekly report by email**, every Monday from 07:00 local time (caught up later in the week if the server was down): VMs with backup problems, failed or stale verifies, VMs with only one backup location, full runs of the week, nearly full datastores and the restore-test status (expired / open / tested this week) — or a short "nothing to report". Language follows `BSENTINEL_REPORT_LANGUAGE`. New switch in the email settings (on by default; requires email to be enabled). Sent at most once per ISO week.

## [v2.13.0] — 2026-10-11

### Added

- **VM history on click.** Clicking a VM row (anywhere except its controls) opens four 30-day charts below it: size, duration, average throughput and share reused from the previous backup — full runs in orange, failed in red, deleted in sage, each bar with a tooltip. Data comes from the new endpoint `GET /api/clusters/{slug}/vms/{id}/history` (404 for VMs of other clusters). Open details follow their row through filters and close when the table is sorted.

## [v2.12.0] — 2026-10-11

### Added

- **"Nur Probleme" filter** at the end of the node filter bar, with a count. It shows VMs whose backup is critical or a warning, whose restore test has expired, whose verify failed or is stale, that have only one backup location, or whose running backup is slower than usual (live). A never-tested restore ("offen") alone is not counted. Combines with the node filter and the stat tiles.

## [v2.11.2] — 2026-10-11

### Fixed

- **Fresh installations failed to start** since v2.10.0: the schema created `pbs_datastore_usage` before the `pbs_connections` table it references. Existing databases were not affected. The table is now created after `pbs_connections`.

## [v2.11.1] — 2026-10-11

### Fixed

- **Release metadata for v2.10.0 and v2.11.0.** Both tags were pushed without bumping `APP_VERSION` (the app kept reporting v2.9.2) and without changelog entries; v2.10.0 also failed CI on a formatting check. This release carries the correct version and the missing notes below. No code changes beyond that.

## [v2.11.0] — 2026-10-11

### Added

- **Second-copy check (3-2-1).** Every backup records its physical location (`backup_events.locations`): a PBS is identified by its certificate fingerprint (else host) plus datastore — from the PVE storage config and the direct PBS connections — so the same PBS configured by IP and by name counts once. A pill in the backup column shows on how many servers the backups of the last 7 days are stored (**×2**), yellow when it's only one.
- **PBS verify status** in the same pill: **✓** verified, **?** no successful verify for 30 days, **✗** verify failed within 7 days. A failed verify triggers the new **"Verify fehlgeschlagen"** notification (once per snapshot).

## [v2.10.0] — 2026-10-11

### Added

- **PBS datastore capacity with forecast.** Each sync reads `status/datastore-usage` (used/total and the PBS's own estimated full date) into `pbs_datastore_usage`. The cluster page shows every datastore under its PBS (e.g. "nas-b1 · 62 %"), yellow at ≥ 80 % or full within 60 days, red at ≥ 90 % or within 14 days. Red datastores trigger the new **"Datastore fast voll"** notification (once per day and store).

## [v2.9.2] — 2026-10-11

### Security

- **CSRF protection.** State-changing requests (POST/PUT/PATCH/DELETE) whose `Origin` or `Referer` points to another site are rejected with 403 (OWASP origin verification; trusted hosts: `Host`, `X-Forwarded-Host` and `BSENTINEL_APP_BASE_URL`). Previously a crafted page could, for example, delete a cluster in a logged-in admin's browser. Requests without either header — the PVE/PBS bootstrap scripts (curl) — keep working. No form or JS changes needed.

## [v2.9.1] — 2026-10-11

### Fixed

- **Dark mode stays readable with any primary colour.** Dark surfaces are darkened until light text reaches 7:1, and button/topbar text is chosen by contrast — a mid-luminance custom primary (e.g. `#4A7EB5`) no longer yields ~3:1 button text. The default theme is unchanged.
- Contrast warnings on the settings page accept only numeric values from the URL; a crafted link can no longer show arbitrary text.
- The hex colour fields no longer truncate pasted values with surrounding spaces.
- `POST /settings/appearance` is a regular (threadpool) route again, so its database calls don't block the event loop.

### Changed

- Theme resolution moved to `app/services/theme_store.py`; the monthly report job no longer imports from the web layer.
- Tests: HTTP round trip of the appearance settings (errors, warnings, forged warnings), the theme-rendering fallback, and dark-mode contrast for several primaries. CI installs `httpx` for FastAPI's test client.

## [v2.9.0] — 2026-10-11

### Added

- **A branded default theme**: a dark-blue primary (topbar, text), a yellow accent for the main action per page (sync, save, PDF snapshot), a blue for running backups, warm light surfaces and borders. Dark mode is derived from the primary.
- **Font Instrument Sans** (SIL OFL 1.1), self-hosted from `static/fonts/` with its license; no request to Google.
- **Settings → Erscheinungsbild:** a branded and a *Neutral* preset (previous colours) plus four overridable base colours (primary, accent, background, running) with live preview, WCAG contrast warnings and reset. All other tones are derived; changes are audited.
- The **PDF report** follows the theme (banner, table heads, cluster headings); text on header surfaces is chosen by contrast so every theme stays readable.

## [v2.8.1] — 2026-10-11

### Changed

- **VM table rows are single-line again.** Backup badges and the policy dropdown sit side by side, the restore badge and interval picker too; both dropdowns are compact.
- **Narrower 30-day bars instead of wrapped cells:** 6 px per day with 2 px gaps (246 px). If the table doesn't fit on one line, the auto-sizer first narrows the bars (down to ~2 px per day) and only then lets name columns wrap. It also re-fits when the table's container changes width.

### Removed

- The "fremde Backups" badge from v2.8.0 — it also fired after a VM rename, which happens regularly. The guest name from backup notes is still stored but not shown.

## [v2.8.0] — 2026-10-11

### Added

- **VMID collisions are detected.** The guest name from each backup's notes (PVE `notes` / PBS `comment`, filled by vzdump's `--notes-template '{{guestname}}'`) is stored in `backup_events.guest_name`. A VM with backups of the last 31 days that belong to a different guest gets a **"fremde Backups"** badge with name and count — typically two clusters writing the same VMID into one PBS datastore without namespaces, or a renamed VM. Warn-only: such backups are still counted, so a rename never causes false "critical" alerts.

## [v2.7.0] — 2026-10-11

### Added

- **Restore interval per VM** via a picker next to the restore badge: 90 days, 180 days (default), 365 days or no test required (stored as `vm_policies.criticality` / `restore_required`). Weekly backups use at least 365 days.
- **Restore test for several VMs at once:** the form's VM list is a multi-select; all entries are validated before any is saved.

### Changed

- **Never-tested VMs are "offen" (open) instead of "kritisch".** They still count as due ("Restore-Tests fällig", metrics, reports) but no longer as critically overdue — "kritisch" now means an expired test. Previously 96 of 97 VMs showed "kritisch", which drowned out real problems.
- Default restore interval for daily backups is now 180 days (was 90); set a VM to "90 T" for the old behaviour.
- VM table: the backup-policy dropdown sits below the status badges and the restore picker below or next to the restore badge, so the 30-day bar keeps its full width (8 px per day).

### Fixed

- Changing a VM's backup policy silently reset its restore requirement; the two settings are now independent.

## [v2.6.0] — 2026-10-11

### Added

- **Slow backups are flagged.** Each VM's typical runtime is the median of its last 10 successful backups (from the task logs, needs at least 3). A running backup whose projected runtime (ETA, else runtime so far) exceeds 1.5× that and is at least 15 minutes longer shows "langsamer als üblich (sonst ~5 min)" in the status bar and row tooltip, and triggers a new **"Backup langsam"** notification once per backup run (Gotify, notification log, PDF).

## [v2.5.0] — 2026-10-11

### Added

- **Details from finished backup jobs.** Each sync reads the logs of vzdump tasks that finished since the last run (looking back 4 days, so multi-day jobs are caught once they end) and attaches per VM: runtime, data transferred, average throughput, share reused from the previous backup, and whether it was a full run (invalid or new dirty bitmap). They show in the 30-day bar's tooltip, e.g. "08.10.: ok · 42 GB · 5 min · ⌀ 43.6 MiB/s · 90 % wiederverwendet" or "… · Voll-Lauf". Best effort: unreadable logs never fail a sync. New columns `backup_events.transferred_bytes/throughput_bps/reused_pct/full_backup`, new table `processed_backup_tasks`.
- **Database tests** (`tests/test_db.py`) against a real PostgreSQL for deleted-VM handling, storages, task-log details and the 30-day data. They run in GitHub and GitLab CI (throwaway service DB, `BSENTINEL_DB_TESTS=1`); see CONTRIBUTING for running them locally.

## [v2.4.7] — 2026-10-11

### Added

- **Read/write throughput for running backups** in the status bar and row tooltip (e.g. "Lesen 154.5 MiB/s · Schreiben 154.5 MiB/s"), taken from vzdump's latest progress line — an average since the previous line, not an instant value.
- **Tooltip per day in the 30-day bar:** date, status and size (e.g. "08.10.: ok · 42 GB"). The bar is now built from HTML elements instead of SVG so it can use the app's instant tooltip; size and colours are unchanged.
- `/healthz` returns the running `version`, so a deploy can be confirmed with a single request.

### Changed

- The `svglib` pin moved to `requirements-nodeps.txt`, used by Dockerfile, GitHub CI and GitLab CI; local setup (README, CONTRIBUTING) installs it the same way, so the PDF tests also run locally.

## [v2.4.6] — 2026-10-10

### Changed

- The compact backup-policy badges (`d` / `w` / `–`) show their full name (täglich / wöchentlich / nie) in the app's instant hover tooltip instead of the delayed native browser tooltip.

## [v2.4.5] — 2026-10-10

### Changed

- **VM table no longer has its own scroll box.** It was limited to the window height and scrolled inside the page; with the running-backups bar and taller rows only about a third of the VMs fit, and the rest hid behind an easy-to-miss inner scrollbar. The table now grows with its content and the page scrolls; on screens ≥ 1200 px the table header sticks right below the topbar.

### Fixed

- Sticky elements assumed a 52 px topbar, which no longer matched the slimmer header; the topbar height is now measured (`--topbar-h`).

## [v2.4.4] — 2026-10-10

### Changed

- **Calmer 30-day sparkline colours in dark mode.** The bars used the bright pastel text colours (`#8dd3b0` green, `#f4a3ad` red), which glare as large fills. They now have their own muted dark-mode colours (green `#2e7356`, orange `#8a6428`, red `#9b3a46`); text, badges and light mode are unchanged.

## [v2.4.3] — 2026-10-10

### Fixed

- **Dashboard missed long-running backups.** The "N Backups laufen" badge was based on the sync's in-progress markers, which are treated as aborted after 6 hours — a 37 TiB backup running for over a day disappeared from the overview while the cluster page (live) still showed it. The dashboard now asks PVE live for all clusters in parallel (max. 6 s); a cluster that is unreachable or too slow falls back to the markers.

### Changed

- Live running-backup data is cached for 20 seconds per cluster and language and shared by dashboard, cluster page and status endpoint.

## [v2.4.2] — 2026-10-10

### Changed

- **Compact backup-policy badges** in the VM table: `d` (daily), `w` (weekly), `–` (never); the full label is in the tooltip. The freed width goes to the policy dropdown, which now shows "wöchentlich" in full.

### Fixed

- The accent bar of a running backup's row covered the start of the node name; the first cell is now indented in running rows.

## [v2.4.1] — 2026-10-10

### Changed

- **"Last backup" column shows only the date.** The running-backup chip is gone; percentage, data written and ETA live in the status bar above the table, the row fill shows progress, and hovering the row shows start, ETA and data volume.
- **Much larger 30-day sparkline:** 8 × 22 px per day with 3 px gaps. It takes the freed width and scales with its column (200–338 px), so the table never scrolls horizontally.

### Fixed

- Badges and pills no longer wrap mid-word when a column gets narrow (e.g. "kritisc/h" in the restore column).

## [v2.4.0] — 2026-10-10

### Added

- **Running backups stand out.** A status bar above the VM table lists every running backup with progress bar, data written and expected finish; clicking an entry scrolls to the VM (resetting the node filter if needed) and highlights the row. The row itself is filled up to the current percentage with an accent bar on the left, and its chip reads e.g. "47 % · bis 23:30" (tooltip: start, ETA, data volume). Replaces the small pulsing badge.
- **Live refresh.** Running backups update every 30 seconds (every 2 minutes when idle) without reloading: new backups appear, finished ones drop out.
- **Dashboard:** each cluster card shows "N Backups laufen" (from the last sync's in-progress markers; tooltip lists the VMs).

### Changed

- **Larger 30-day sparkline** (6 × 16 px per day instead of 3 × 8 px); empty days are slightly more visible.

### Fixed

- Several JS texts on the cluster page referenced translation keys that don't exist and showed the raw key (`js.backup_running`, `js.sync_completed`, `js.data_refreshing`, …); they now use the existing keys.
- On phones, the last-backup date next to a running-backup chip wrapped character by character.

## [v2.3.4] — 2026-10-10

### Fixed

- **Backup progress start time was off for large VMs** (e.g. 20:35 instead of 20:05). v2.3.3 derived the VM start as "now − elapsed", assuming the latest progress line had just been written — but large VMs log progress only every ~30 minutes. The VM start is now read from its own log section: the PBS archive name (`vm/103/2026-10-09T18:05:06Z`, UTC) or, for non-PBS targets, `Backup started at …` (node local time). The ETA is VM start + elapsed × 100 / percent and no longer depends on when the page is viewed.

## [v2.3.3] — 2026-10-10

### Fixed

- **Backup progress tooltip showed a start time and ETA in the past.** "Start" was the start of the whole vzdump job and the ETA was job start + the current VM's extrapolated runtime — wrong for every VM but the first in a multi-VM job (e.g. "Start 19:30, ETA 19:36" while the backup was still at 25 % at 21:3x). Start and ETA now refer to the VM currently being backed up (start = now − its runtime, ETA = now + remaining time). The job start is still shown until the VM reports its first progress line.
- Tooltip times and the "sync failing for 24h" notification are now formatted explicitly in `BSENTINEL_DEFAULT_TIMEZONE`, like the rest of the UI, instead of relying on the container's local time zone.

## [v2.3.2] — 2026-10-10

### Fixed

- **Running-backup indicator showed the wrong VM.** A scheduled vzdump job backs up several VMs one after another in one task; the VMID was taken from the *first* "Starting Backup of VM …" line, so e.g. VM 100 was shown as running while VM 103 was being backed up. Progress, delta and ETA were also read from the whole job log and could show a finished VM's 100 %. Only the log section of the VM currently running is evaluated now.

### Added

- **Deleted VMs show where their remaining backups are.** The "gelöscht"/"deleted" badge tooltip lists the storages still holding a backup (e.g. `Backups noch auf: pbs-hamburg`). Each backup now records the set of storages it was seen on in the last sync (new column `backup_events.storages`) — one backup can sit on several storages, such as a PBS datastore plus an offsite sync copy attached in PVE.
- **Notifications and sync logs in English.** Gotify/email alerts, the monthly report email, the PVE/PBS sync logs and the auto-generated report title follow `BSENTINEL_REPORT_LANGUAGE` (`de`/`en`), which now acts as the server-side language for everything generated without a browser. Request-bound texts (Gotify/email test results, backup progress tooltip, report page title) follow the user's UI language.

## [v2.3.1] — 2026-10-10

### Fixed

- **Wrong plural in the dashboard cluster badge** ("2 Warnung" → "2 Warnungen", "2 warning" → "2 warnings"); the stat tiles below the numbers now read "Warnungen"/"warnings".
- **Untranslated or inconsistent UI texts**: German UI no longer shows "Copy", "Copied", "stale" or "pending"; consistent hyphenation ("PBS-Sync-Log", "Live-Sync-Log", "Restore-Tests", "PBS-Bootstrap"); hardcoded template strings (copy buttons, stale badge, PBS bootstrap heading, SSL/STARTTLS options, log heading) now go through i18n; smoother English wording ("Delete cluster?", "Refreshing page …", "Updating data …").
- **Sparkline label** said "14 days" although the chart shows 30 days.
- **German notifications**: "vor 1 Tag" / "1 Tag überfällig" instead of "Tagen"/"Tage"; "Backup-Größenanomalie"; "Zugangsdaten" instead of "Credentials".
- **German PDF report** used the English column abbreviations "Encrypted"/"Verify"; now "Verschl."/"Verif.".

### Documentation

- German user and admin guides now use real umlauts and ß instead of ae/oe/ue/ss transliterations; table-of-contents anchors updated accordingly.

## [v2.3.0] — 2026-10-10

### Added

- **VMs deleted from Proxmox are now detected.** Each sync flags VMs that PVE no longer reports (new column `vms.missing_since`; cleared again if the VMID reappears). While backups of such a VM still exist it stays in the cluster table, greyed out with a **gelöscht**/**deleted** badge; it no longer counts as critical, triggers no backup-critical notifications and needs no restore tests.
- **Deleted VMs without any remaining backup are removed from the database** at the end of the sync (cascading to policies, restore tests and backup events). The cleanup is skipped — with the reason in the sync log — if PVE returned 0 VMs or any PVE node, PVE backup storage, PBS connection, PBS datastore list or PBS datastore could not be read in that sync. As a second safeguard, such VMs are also filtered out of all views.

### Fixed

- **Backups of deleted VMs were wrongly flagged as removed.** Both the PVE storage scan and the PBS snapshot scan only considered VMIDs currently present in PVE, so snapshots of deleted VMs that still existed on a storage or PBS were marked `removed_at` on every sync. All VMIDs ever seen in the cluster are now included; affected backups are restored on the next sync.

### Changed

- A PBS connection whose datastore list or any single datastore fails is now reported as failed instead of OK.
- Slimmer header bar and smaller brand logo.

## [v2.2.11] — 2026-06-09

### Changed

- **Restore-Test column in the cluster overview now shows just a status badge** (`ok` / `Warnung` / `kritisch`) instead of the full result icon, recovery-type icon, date and duration. That detail was too noisy for an at-a-glance table; the date, duration, recovery type, interval and age are now in the badge's hover tooltip, and the full history remains in the "Letzte Restore-Tests" panel below.

## [v2.2.10] — 2026-06-09

### Fixed

- **Setting a VM's backup policy to "auto" returned a raw JSON error** (`422 … backup_policy_override Field required`). The "auto" option submits an empty value, which the required `Form(...)` field rejected. The field now defaults to an empty string (`Form("")`); the handler already normalises `""` to "no override".
- **The Node column collapsed to ~5 lines when a restore "Warnung"/"Kritisch" badge appeared.** The badge widened the restore column, and the auto-sizer squeezed the first column with no lower bound (its `overflow-wrap: anywhere` let it shrink to a couple of characters). The wrappable text columns (Node, VM) now have a `min-width` floor, so they wrap to at most two lines and the restore badge drops below the date instead — a balanced layout. The mobile card view is unaffected.

## [v2.2.9] — 2026-05-29

### Documentation

- Updated the user guides (DE/EN) to cover the recent UI behaviour: the **restore-test due badge** and its interval-aware warning lead time (1 month for yearly, 2 weeks for quarterly intervals), and the **mobile card layout** of the VM table on narrow screens.

## [v2.2.8] — 2026-05-29

### Changed

- **Backup-status cell reads as a clean two-line card on mid-width screens (≤ 1100 px)** instead of a cramped 2×2 grid: the status badges (kind · severity · source) sit on the first row, the policy selector on its own row below. Wide screens keep the single-row layout; the mobile cards inherit the same tidy two-line arrangement.

## [v2.2.7] — 2026-05-29

### Fixed

- **Header wrapped onto a second row on medium screens** when the logged-in user's name was a long email. The user label is now hidden at ≤ 920 px (the logout icon stays) and the header actions never wrap, so the bar stays a single row at every width.
- **Backup-status pills overlapped** (`täglich`/`ok`, `PBS`/select) when the column was squeezed: the responsive 2-column grid used `minmax(0, …)` and could collapse below its content. Switched to `max-content` columns.

### Changed

- **Mobile cards are more compact.** Rich fields now sit horizontally (label left, value right) instead of label-on-top, so each card is shorter. The 30-day sparkline stretches to fill the row and is finally legible; the restore-test info stays on as few lines as possible.

## [v2.2.6] — 2026-05-29

### Changed

- **VM table becomes one card per row on phones (≤ 640 px).** Horizontal scrolling of a 7-column table hid most of each row; each row is now a labelled card (Node / VM / VMID / last backup / 30-day trend / backup / restore-test), so nothing is off-screen. Simple fields show label-left / value-right; rich cells (sparkline, backup controls, restore-test) put the label on top with the content below. The column auto-sizer stands down in this mode.

## [v2.2.5] — 2026-05-29

### Fixed

- **Header collapsed into a broken vertical column on narrow screens.** A `@media (max-width: 920px)` rule forced `.topbar`/`.topbar-actions`/`.topbar-user` to `flex-direction: column`, stacking the logo, nav icons, language/theme toggles and logout into a left-hand column. The header now stays a single horizontal bar at every width (its actions are compact icons); the user label is hidden below 640 px, leaving the logout icon.
- **VM table wrapped character-by-character on phones.** With the new column auto-sizer, very narrow viewports (e.g. 375 px) where even fully-wrapped columns can't fit caused names to break one letter per line. The auto-sizer now falls back to clean single-line cells with horizontal scroll when wrapping can't make the table fit.

## [v2.2.4] — 2026-05-29

### Fixed

- **Restore-test warning fired far too early.** The warning lead time was a flat 30 days before the due date regardless of interval. It is now interval-aware: **1 month** ahead for yearly intervals (≥ 180 days), **2 weeks** ahead for quarterly (or shorter) ones.
- **Missing translations `common.node` / `common.vm`.** The cluster VM-table headers used the singular keys, but only the plural `common.nodes` / `common.vms` existed, so the raw keys showed up. Added "Node" / "VM" in both locales.
- **Seven keys were missing from `en.json`** (`cluster.{pve,pbs}_sync_log_title`, `cluster.show_pbs_sync_log`, `cluster.{restore_tests,sync_log}_eyebrow`, `settings.{pve,pbs}_sync_log_title`). English users saw the raw keys because the fallback only resolves de→en. Both locales are now fully in sync (266 keys each).

### Changed

- **VM-table column layout now auto-sizes via JavaScript** to minimise wrapping. Every column is kept on a single line; only when the table is wider than its container do columns wrap, lowest-priority first (node → VM → restore-test), so as little wraps as necessary. Recomputed on load, resize, font load, and node/stat filtering.

## [v2.2.3] — 2026-05-29

### Fixed

- **Restore-due hover tooltip showed raw placeholders** (`Intervall: {interval} Tage, Alter: {age} Tage`) on the cluster detail page. The `cluster.interval_days` / `cluster.age_days` strings used `{interval}` / `{age}`, but the template passes `days=…`, so nothing was substituted. Both strings now use `{days}` to match the call site.
- **Gotify "backup critical" notification said "Letztes Backup: seit 3 Tagen".** Corrected to the grammatically right "vor 3 Tagen".

## [v2.2.2] — 2026-05-04

### Fixed

- **Successful backups stuck as "failed"** for VMs whose in-progress stub had been marked failed by cleanup before the real PBS snapshot rolled in. The `ON CONFLICT` rule in `sync_backup_events_for_source` now lets a real `size_bytes > 1` event override a stale failed status, and migration #1 backfills the existing DB to flip those rows from `failed` → `ok`.
- **Restore-test save crashed with HTTP 500** when the operator pasted a multi-KB Proxmox task log into `evidence_note`. The Pydantic `max_length` was 500 — raised to 50 000 (the DB column is `TEXT` anyway). Validation errors now return HTTP 400 with a readable message instead of bubbling up as a 500.
- **Cluster detail page dumped the full restore-test log inline.** Each restore entry now shows only date / result / duration plus a small "Log anzeigen" / "Show log" pill that opens the existing sync-log panel.
- **`backup_kind_label` rendered hardcoded German on the EN locale.** "täglich" / "wöchentlich" / "nie" now go through `t("cluster.policy_*")`, so the EN UI sees "daily" / "weekly" / "never" / "auto".
- **Sparkline showed yesterday as the rightmost dot** when viewed in the morning. The day-axis is now wall-clock today; the 12 h backup-day offset still applies to event bucketing, not to the axis itself.
- **Restore-test inline log click handler** generalized — any element with `data-log` now opens `#sync-log-panel`.

### Added

- DB migrations framework now has its first migration (re-classify failed-but-large `backup_events` as `ok`).

## [v2.2.1] — 2026-04-19

### Fixed

- **Pages crashed with `unhashable type: 'dict'`** after upgrading to FastAPI 0.135.3 / Starlette 0.40+. The `TemplateResponse` signature now takes `request` as the first positional argument; all five call sites were updated.
- **No sparkline dot for long overnight jobs.** A backup job starting at 20:00 and finishing the next morning landed on the wrong day — or was marked `failed` mid-run by the stub cleanup. Default `BACKUP_DAY_OFFSET_HOURS` is now 12h (noon→noon "backup day"), and `cleanup_stale_inprogress_backups()` only deletes stubs that have a later successful event for the same VM, or marks them failed after 48h of no successor.
- **SSL / certificate errors were retried.** The API client no longer burns 4.5s of backoff on errors that will never succeed on retry.
- **Background sync task was not awaited on shutdown** — now drained cleanly via `await sync_task` after cancel.
- **`notify_sync_overdue()` type hint** tightened from `object` to `datetime | None`, with consistent timestamp formatting.

### Changed

- Dependencies bumped via Dependabot: `fastapi` 0.116.1 → 0.135.3, `uvicorn` 0.35.0 → 0.44.0, `psycopg` 3.2.9 → 3.3.3, `pydantic` 2.11.7 → 2.13.2, `reportlab` 4.4.3 → 4.4.10, `python-multipart` 0.0.20 → 0.0.26.
- Docker base image: `python:3.12-slim` → `python:3.14-slim`. Dependabot is now blocked from auto-bumping the Python base minor/major.

### Added

- GitHub community files: `CODE_OF_CONDUCT.md`, issue/PR templates, `FUNDING.yml`.
- GitHub Actions workflows: `ci.yml` (lint + tests), `codeql.yml` (weekly security scan), `release.yml` (auto-release from CHANGELOG on tag push).
- Extended README badges: CI, CodeQL, release, last commit, stars.

## [v2.2] — 2026-04-14

### Added

**Documentation & Community**
- `SECURITY.md` with vulnerability disclosure policy and supported versions
- README badges (License, Python, FastAPI, PostgreSQL, Docker, ruff)
- `.github/dependabot.yml` for weekly pip, docker, and github-actions updates
- Proxmox compatibility matrix (PVE 8.x/9.x, PBS 3.x/4.x) + required token permissions
- Plain Nginx reverse-proxy config snippet in admin docs (EN + DE)

**Audit**
- `db.append_audit_event()` helper for lifecycle events
- New audit events: `cluster.created`, `cluster.renamed`, `cluster.deleted`, `cluster.bootstrapped`, `pbs.added`, `pbs.deleted`, `pbs.bootstrapped`, `restore_test.added`
- Settings audit view increased from 20 to 50 entries

**Database**
- Lightweight migrations framework in `app/db_migrations.py` with numbered ledger (`schema_migrations` table)
- Connection pool tuned: `min_size=2`, `max_size=15`, 10s acquire timeout, 5min max idle

**PDF Report**
- Full i18n support via `BSENTINEL_REPORT_LANGUAGE` (de / en)
- Language-specific date/number formatting (DE: 1.234, EN: 1,234)

**Frontend**
- `/notifications` click-to-expand rows reveal full title + message with monospace formatting

**Tests**
- `test_i18n.py` — translation fallback chain, placeholder substitution
- `test_footer_parsing.py` — `_parse_footer_links` edge cases
- `test_api_client.py` — retry status code classification
- `test_notification_pdf.py` — label dict completeness + section assembly

### Changed

- `static/app.js` (528 lines) split into 6 thematic modules under `static/js/`: `common.js`, `bootstrap.js`, `lightboxes.js`, `tables.js`, `sync.js`, `settings.js`
- Admin docs updated with `BSENTINEL_REPORT_LANGUAGE` env var

## [v2.1] — 2026-04-14

### Added

**Notifications**
- `/notifications` page with paginated 30-day log, color-coded type badges, channel pills
- Notification log persistence — every Gotify / Email send is recorded in the database
- Notification filters (type / cluster / channel) on `/notifications`
- CSV export via `/notifications.csv` (preserves active filters)
- Persistent notification dedup cache (survives restarts, atomic across threads)
- Notification section appended to the monthly PDF report (NIS2 Art. 21 / 23 evidence)
- Bell icon in header nav linking to `/notifications`

**Observability & Security**
- Prometheus-compatible metrics at `/metrics` (cluster sync health, severity counts, unencrypted backups, restore overdue)
- `X-Request-ID` middleware for log correlation
- Security headers (CSP, X-Frame-Options, X-Content-Type-Options, Referrer-Policy, Permissions-Policy)
- API retries with exponential backoff for transient 5xx / network errors
- Non-root Docker user (uid 1000)
- Startup refuses to start if `BSENTINEL_SECRET_KEY` is missing or invalid
- Direct `/favicon.ico` route

**Documentation**
- `CONTRIBUTING.md` with development setup, testing, and PR guidelines
- `CHANGELOG.md` following Keep a Changelog format
- Architecture Decision Records (ADRs) in `docs/adr/`
- PNG versions of architecture diagrams for blog posts

**Tooling**
- Pre-commit hooks and ruff linter configuration (`pyproject.toml`)
- GitLab CI lint and test stages before deploy
- Tests for i18n, footer parsing, API retry logic, and notification PDF generation

### Changed

- `docker-compose.yml` now loads `.env` for the app container via `env_file`
- `BSENTINEL_INSECURE_SSL` default in `docker-compose.yml` is now `false` (was `true`)
- All dependencies in `requirements.txt` are pinned to exact versions
- Monthly report generation is now self-healing — generates missed reports on first run after month-end, using the configured timezone instead of UTC
- OAuth2-Proxy skip-auth routes default now includes `/healthz` and `/metrics`

## [v2.0] — 2026-04

The first open-source-ready release.

### Added
- Full internationalization (DE / EN) via cookie-based language switcher
- Light / Dark / Auto theme toggle (persisted in localStorage, no flash on load)
- Inline SVG icons throughout (replaces custom icon font)
- Fixed header navigation with active-state indicators (Home, Reports, Notifications, Settings)
- Architecture diagrams in German and English (`docs/architecture-{en,de}.svg`)
- Bilingual user and admin documentation (`docs/user-docs-{en,de}.md`, `docs/admin-docs-{en,de}.md`)
- `backup.sh` helper for PostgreSQL database backups
- `FOOTER_LINKS` environment variable (format: `Label1|URL1,Label2|URL2`)
- `COPYRIGHT_TEXT` environment variable

### Changed
- Credentials externalized from `docker-compose.yml` — all defaults are now placeholders
- CI/CD configuration uses only three variables (`DEPLOY_USER`, `DEPLOY_HOST`, `DEPLOY_PATH`)
- `APP_VERSION` hardcoded in `app/config.py` instead of built from git SHA
- Dockerfile simplified — single stage, no git-info step
- All hardcoded German text converted to translation keys (~170 keys)
- Dark mode driven by `html[data-theme="dark"]` instead of `@media (prefers-color-scheme)`
- CSS button variables (`--btn-bg`, `--btn-text`, `--btn-border`) now adapt per theme

### Removed
- Custom icon font (`static/icons.woff2`)
- `@media (prefers-color-scheme)` rules (replaced by theme toggle)
- Company-specific branding, URLs, and references from tracked files
