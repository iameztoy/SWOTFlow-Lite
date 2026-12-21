# Release history

## 0.24.1 - 21 December 2026

- Automatic processing detects a persistent database lock on the affected operation. After five minutes Lite can reopen an idle connection. After 30 minutes it reports the stall and releases eligible waiting connections between attempts. Active commits keep their original transaction.
- Database waits in background downloads, extraction and mosaicking honor Stop. Slow tasks alone never trigger recovery. A lock held indefinitely by another process can still delay work that depends on that database.
- Existing projects retain the same source checks, upload receipts, limits and cleanup rules. Update while idle, reopen the same project and select **Start / Resume**.

## 0.24.0 - 21 December 2026

- After a NASA HTTP 401 reconnect, Lite verifies each replacement against NASA's checksum even when Windows reports the same size and timestamps as the rejected file. Files already verified in the batch are reused.
- Automatic processing coordinates project writers and waits for busy SQLite databases. The Process panel identifies the database, operation and retry delay. Stop remains available.
- **Unattended recovery** extends temporary Google and Earth Engine retries to inventory pages, task checks and eligible interrupted transfers. Independent files can proceed. Retry sleeps pause the monitoring budget.
- Resume keeps the same project, request identifiers, checksum checks, native grids, staging limits and verification requirements. No additional pixel comparisons or data migration are needed.
- Fresh Apple Silicon installations verify the conda-forge archive and the same pinned micromamba executable. Existing installations need no setup changes.
- To update, wait until idle, choose **Check for updates… → Install → Restart Lite**, open the same project, confirm **Unattended recovery** and use **Start / Resume**.

## 0.23.4 - 18 December 2026

- **Automatic storage recovery** checks saved Earth Engine tasks and attempts eligible retained uploads before a storage pause when verified local mosaic cleanup is enabled. Existing Cloud reservations take priority. With ingestion overlap enabled, Lite can use a spare upload slot while a slow task is still running. Lite rechecks space after verified cleanup and continues when the next batch fits.
- **Unresolved mosaics** keep their original receipts. Each eligible file gets at most one extra handoff for space per run, alongside the normal recovery schedule. Files without valid evidence remain held. If cleanup cannot free enough space, the configured storage limits still apply.
- **Faster repeated coverage checks** reuse the acquisition identity parsed from each exact planned NASA filename. The app still reads current receipts, matches complete source groups and checks for conflicting ownership. Project databases, checksums, science settings and upload limits are unchanged.

## 0.23.3 - 18 December 2026

- **Unattended recovery** gives due NASA retries priority over starting another download ahead of schedule. Automatic runs give eligible Cloud transfers a catch-up attempt before a prolonged NASA wait.
- **Retry held extraction and mosaic groups once after other batches** now includes problems reported by the uploader after the controller moves on, including a late failure after the final NASA retry. Unresolved groups remain visible and incomplete.
- **Cloud uploads** can wait through temporary bucket check failures. If Earth Engine accepts a request but the reply is lost, the saved request keeps its ID. Other TIFFs can wait safely on disk or in staging when the ingestion slots are full.
- **Windows** requests protection from automatic idle sleep throughout automatic processing, including Cloud waits. A reboot or sign-out still requires Start / Resume.
- Existing plans, source checks, mosaicking, staging limits and Earth Engine verification stay in place. Both recovery options retain their saved settings.

## 0.23.2 - 18 December 2026

- **Automatic recovery** now checks the remaining local mosaics after verified cleanup when part of a batch is waiting for NASA. A TIFF already confirmed in Earth Engine can be reused without sending a deleted local copy to the uploader.
- **Local mosaic failures** hold the affected group for Resume. Verified siblings and later batches can continue. Statistics keeps the affected inputs and the reason for the hold alongside outstanding NASA retries. Ownership conflicts, inaccessible projects and storage limits still require attention.
- **Verification** calculates the TIFF's SHA-256 and Cloud Storage MD5 together when creating a new transfer receipt. The final pre-transfer check remains in place. The automatic route checks Earth Engine revision, metadata and grid alignment without a pixel comparison.
- **Download progress** separates selected inputs from exclusions and distinguishes sources covered by verified local mosaics from verified Earth Engine sources. Existing plans, checkpoints, staging limits and scientific settings stay in place.

## 0.23.1 - 16 December 2026

- **Automatic recovery** keeps a failed Earth Engine lookup or isolated transfer rejection from holding up unrelated mosaics. Later attempts recheck staged copies and retain the same request ID for uncertain submissions.
- **Local processing** holds incomplete groups on named download or raster read failures. A native decoder crash with no file diagnosis leaves the unfinished batch for review and Resume.
- **Statistics** shows the failure stage, time and retry counts. Existing projects keep their plans, source checks, metadata, disk reserve and staging limits. See [recovery instructions](docs/lite-setup.md#what-happens-if-a-file-fails).

## 0.23.0 - 16 December 2026

- **Apple Silicon Macs** can install from the same release ZIP as Windows. The [Mac guide](macos/README.md) includes setup, launch instructions and a first local run.
- **Projects and updates** use the shared workflow. A Mac uses its local GDAL environment. When you import settings from another platform the preview suggests the receiving machine’s interpreter. Existing Windows projects keep their settings and history.
- **macOS integration** protects saved sign-ins with Keychain and requests idle sleep prevention during desktop jobs. NASA source checks, raster processing, metadata, Resume, Statistics and cleanup rules stay the same.

## 0.22.0 - 15 December 2026

- **Project → Export settings…** saves the current choices to a small JSON file. **Import settings…** opens a preview where you can choose a fresh project folder and review the GDAL path, Earth Engine collection and automatic start option.
- Settings include the selected UTM tiles, dates, processing and cleanup options, worker counts, storage limits and Cloud configuration. The new project gets its own folders, records and Statistics. Credentials, files, tasks and processing history stay out of the template.
- Existing project transfers and Resume still use their original checkpoints. See [Reuse project settings](docs/lite-setup.md#reuse-project-settings).

## 0.21.0 - 15 December 2026

- **Process → Unattended recovery** is optional and starts off. It retries temporary NASA catalogue and transfer failures after 1, 5, 15 and 30 minutes, then hourly while the app stays open. It respects server delays and limits requests during a sustained outage.
- Complete groups can proceed while affected groups wait. **Statistics → Project integrity** keeps the outstanding filenames. The batches table shows the scheduled retry in UTC. Stop and project transfer requests interrupt the wait.
- Cancelling Google consent preserves an existing authorization. Cloud explains how to check it and when to sign in again. Closing an active window now asks before requesting a stop.
- Existing projects keep their plans, source checks, raster processing, metadata, task identities, storage limits and cleanup rules. See the [preflight checklist](docs/lite-setup.md#unattended-recovery).

## 0.20.0 - 14 December 2026

- **SWOTFlow** opens on an illustrated Home page with shortcuts to create, open or import a project. Existing Lite installations use the same launcher and updater.
- Before removing verified copies, SWOTFlow checks the saved native grid against the elevation and quality band metadata in Earth Engine. A different CRS, size, pixel spacing or origin holds that mosaic for review. Verification adds no remote pixel reads.
- **Statistics → Project integrity** shows the planned sources and mosaics, matching EE evidence, duplicate memberships, recovery work and remaining Cloud copies. An explicit comparison of two collections finds matching source lists without modifying assets.
- Statistics reuses filenames and file history within each refresh. Inventory and scheduler checks avoid repeated database reads and checkpoint writes. Transferred projects retain earlier stage history even when the original drive is unavailable.
- Three optional controls cover adaptive NASA transfers, a final catch-up pass for named local failures and shared bucket usage. All start off. See [performance and cost considerations](docs/batch-overlap.md#optional-controls-in-v0200).
- v0.19.2 projects keep the same grouping, overlap rules, raster values, filenames, metadata, source checksums and task identities. A worker already running continues on its installed version.

## 0.19.2 - 6 December 2026

- Lite retries a plan or stage checkpoint save when a Windows reader briefly blocks replacement. The previous checkpoint stays readable throughout the retry. Once the file is available, processing continues with the same NASA selections and upload receipts.
- Stage-history CSVs are published from the same snapshot as the Resume JSON. Persistent access and disk errors remain visible for recovery.

## 0.19.1 - 6 December 2026

- On Windows, extraction, mosaicking and other background stage workers run without opening terminal windows. Progress and errors continue to appear in Lite and its stage logs. Background GDAL and update checks use the same window setting.

## 0.19.0 - 6 December 2026

- **Process → Authenticate NASA** accepts an Earthdata sign-in directly inside Lite, including while a run is open. The default keeps it in memory. An optional checkbox saves it with Windows user encryption for future launches on this PC. Use the same dialog to forget it. Project exports exclude credentials.
- NASA downloads reconnect automatically after an expired session. Concurrent downloads share the renewed session. Temporary sign-in outages retry with backoff and respect Stop. A rejected password prompts for attention and is not repeatedly submitted.
- After reconnecting, Lite retries only missing or checksum-failed originals. Verified sources retain their receipts. Incomplete groups remain visible for catch-up and Resume, and cannot authorize mosaic upload or cleanup.

## 0.18.2 - 6 December 2026

- Automatic runs now wait through longer Google sign-in refresh and Earth Engine startup outages. Lite uses the saved authorization, reports its next connection attempt, honors Google's retry interval and continues once the service responds.
- This recovery works in sequential upload and sync stages, the batch-ahead publisher and parallel Cloud Storage transfers. **Stop after current stage** ends a reconnect wait. A revoked Google authorization prompts for sign-in. Certificate or proxy denials are reported for review.
- Only the token exchange and read-only startup requests receive these additional attempts. Ingestion submissions and bucket deletion keep their existing journal and verification rules.

## 0.18.1 - 6 December 2026

- Earth Engine discovery, automatic Google token refresh and inventory reads now have connection and read timeouts. Lite retries interrupted reads and token exchanges up to three times. Image imports keep their existing journaled request IDs. Only a confirmed HTTP 404 can mark an asset absent.
- An interruption while checking an already staged TIFF before submission gets its own retries. A later batch can reuse the verified bucket generation or restage the retained TIFF after a recorded cleanup. Statistics keeps it pending until Earth Engine verifies its provenance.
- Verified NASA scans use the known POCLOUD provider for both SWOT catalogues. Temporary connection and service failures keep the entire unverified window pending for catch-up and Resume. Other windows can continue. A partial catalogue cannot authorize a mosaic.
- A rejected Earthdata sign-in leaves the session ready for a new sign-in. Existing projects retain their saved plan, upload history and processing settings.

## 0.18.0 - 6 December 2026

- Process offers an optional **Also prepare and upload complete groups during cleanup** setting for automatic zone/hemisphere runs. Once all mosaics in the previous batch have verified source membership, one worker can clean its originals and extractions while the next batch prepares complete passes for the existing Cloud uploader. Existing projects keep their previous setting.
- Early NASA transfers prioritize whole passes that fit the limit of eight originals and 256 MiB. During overlapping cleanup, one download writer and one local processing worker share the disk. The configured disk reserve, retained mosaic limit and Cloud staging cap still apply.
- Extraction records SHA-256 alongside NASA’s checksum in the same read. Automatic zone cleanup can use that receipt and read the original once immediately before deletion. Older receipts remain usable. A changed file or downstream receipt prevents deletion.
- Statistics shows batches awaiting local cleanup separately from verified EE coverage. Resume retries outstanding cleanup from the saved batch. Project export and catalogue updates preserve its ownership.

## 0.17.0 - 5 December 2026

- The Project tab can finish the current batch and enabled cleanup for a smaller ZIP, or stop after the current stage and include retained inputs. It previews the archive size and pauses the sending copy after a successful export.
- Import into an empty folder on another drive or computer. Lite verifies the files, relocates local paths and retains NASA checksums, batch and update history, Cloud ownership, generations, ingestion task IDs and Statistics.
- The receiving computer uses its own GDAL and authentication. The first Cloud operation reconciles the saved project with its original bucket and EE collection before admitting new uploads.

## 0.16.0 - 5 December 2026

- Zone batches read each producing cleanup manifest once across their latitude bands. Each deletion still checks the current downstream receipt and file bytes. Per-tile file and byte counts remain in the usual checkpoints.
- Process offers an optional early NASA download during verified zone cleanup. One writer starts the next untouched batch within the configured disk reserve. Normal processing adopts the same transfer and catalogue selection. The option starts off and applies to all preparation windows.
- A completed mosaic stage can repeat the last ready notification inside its multiline log summary. Only the original worker notification now enters the upload queue.
- Statistics shows whether early downloading is enabled. Earth Engine admission, the staging cap and the rules for removing verified Cloud objects continue to use the existing Cloud worker.

## 0.15.0 - 5 December 2026

- Process can extract and mosaic complete date/pass groups during the remaining NASA downloads. The option starts enabled. Both tile and zone/hemisphere workflows use the saved catalogue membership, checksums and existing scientific processing.
- The automatic uploader can recover one older interrupted bucket transfer at each eligible later batch handoff. It reuses the saved ingestion identity, respects staging and ingestion limits, and backs off on repeated interruptions. Other ready mosaics can proceed.
- A temporary Earth Engine submission error such as HTTP 502 is retried using the original request ID and manifest. The staged file stays protected until the matching asset is visible. Independent submissions can use the remaining slots. Statistics shows an unresolved response separately from verified ingestion.
- Resume reuses completed group receipts. Statistics records recovered uploads under the original batch and counts each verified mosaic once. Cloud Statistics also reports how many mosaics received a later-batch retry.

## 0.14.3 - 5 December 2026

- When a preferred NASA download, extraction or mosaic fails for an identified file, Lite can finish independent date/pass groups inside the same window. It retains the full catalogue decision, records the affected filenames, and reuses complete verified outputs on Resume.
- Automatic Cloud uploads give transient transfer errors at least three attempts, with a short backoff. Independent mosaics continue while a file waits for recovery or staging capacity. A bounded catch-up uses saved transfer sessions and Earth Engine request IDs. Statistics distinguishes pending files from confirmed Earth Engine coverage.
- One-batch lookahead saves local completion independently of the preceding upload. Resume also recognises locally completed grouped windows from earlier versions after validating their outputs and cleanup checkpoints.

## 0.14.2 - 4 December 2026

- Cloud can send cycle and pass IDs as numbers to Earth Engine collections that require FLOAT64. New projects use the existing three-digit text format by default. Both formats keep the original filenames and source history.
- Resume applies the selected format to new submissions and retries of confirmed failures. An outstanding request keeps its original metadata and request ID. Verified ingestions and staging cleanup use the metadata sent for that request.
- The Earth Engine import request now explicitly includes its saved deduplication ID. An older submission with a lost response is held for reconciliation.
- Saving a different destination after Catalogue / plan now explains how to open a separate project before any upload history is mixed.

## 0.14.1 - 4 December 2026

- Resume and Statistics recheck a batch previously marked complete against its saved Earth Engine evidence. A missing or changed image is flagged for review. A recorded ingestion covering the outstanding inputs is shown as pending.
- Statistics counts each newly confirmed ingestion while the rest of the batch is processing. The update summary identifies confirmations made since the last collection inventory. A tile receives its final completion status after the collection inventory confirms coverage across the selected dates.

## 0.14.0 - 4 December 2026

- **Check for updates…** shows the latest stable GitHub release. Install it while Lite is idle and restart when ready. Work PCs can use an existing Python installation without Git or a GitHub login.
- Lite verifies the release files against the published commit and checks that the new application can load. Updates install side by side. A failed startup returns to the preceding version.
- **Enable_Lite_Updates.pyz** enables in-app updates on older ZIP installations. Projects, scientific settings, Resume records and Statistics stay in the original data folder.

## 0.13.0 - 4 December 2026

- Fully automatic processing with **Prepare one batch ahead on disk during Cloud uploads** now sends each finished mosaic as soon as its exact NASA group and TIFF are verified. Tile and zone/hemisphere projects use their existing saved plans.
- A single Cloud publisher enforces the configured staging bytes, transfer concurrency, EE ingestion slots and unfinished-batch limit. Early uploads may reserve one extra TIFF beyond the active EE slots, within the staging cap.
- Resume can finish local cleanup even when all of a batch's mosaics have already reached EE. Statistics shows the number of mosaics ingesting and verified in each processing batch. Partially completed per-band cleanup is revisited on Resume.

## 0.12.1 - 4 December 2026

- Before writing a mosaic or sending it to the bucket or Earth Engine, Lite checks the complete planned membership. Previously cleaned inputs can reuse a proven complete output. Statistics and Resume reject two partial source lists masquerading as one complete mosaic.
- A transient bucket deletion failure now gets bounded retries during the same Cloud session. Each attempt rechecks the verified EE asset and exact staging generation.

- When a preferred NASA file fails to transfer or fails its byte or checksum check, Lite holds the batch and continues independent batches. It makes one catch-up pass per Start / Resume, reusing verified originals. This also applies when preparing one batch ahead.
- Files that GDAL identifies as unreadable source products are held for review and Resume. Statistics under **Files and lineage → NASA inputs awaiting recovery** lists affected filenames. The stage history retains failed attempts after recovery. An unavailable catalogue search can identify only the affected window.
- Exact-tile processing now also checks the saved batch source-list checksum against the fresh or resumed selection before processing. A failed input stage cannot trigger an upload repair for that batch. Existing project settings, asset IDs and source receipts remain compatible.

## 0.12.0 - 4 December 2026

- Catalogue / plan checks each batch against the completed NASA selection before saving. Every preferred filename and provider checksum must appear exactly once across the planned batches. Previously started zone windows retain their checkpoints.
- Cloud can reclaim recoverable automatic staging after an interrupted run. Lite checks the local mosaic and its source receipt, confirms that the intended EE asset is absent, and checks bucket ownership, checksum and generation. Known failed tasks must be terminal. Active or uncertain submissions retain their staging copies.
- Resume re-admits released mosaics under the staging cap. Statistics records the release separately from verified EE ingestion. If Lite loses power or network access, cleanup can finish on a later connected run.

## 0.11.1 - 4 December 2026

- Lite checks each Earth Engine inventory before saving it or using it to confirm an upload. A repeated asset ID or pagination token triggers up to two fresh reads from the first page. Persistent failures retain the previous snapshot, and an asset from another collection is reported with its ID.
- Statistics identifies invalid saved listings. In the same project, Cloud → Sync EE / clean verified copies refreshes the inventory and applies the configured cleanup checks. Start / Resume uses the existing plan and upload history.

## 0.11.0 - 3 December 2026

- Added optional one-batch local preparation during Cloud uploads for automatic tile and zone processing. The default is off. A single Cloud publisher checks frozen TIFF and source receipts, honors staging and ingestion limits, and uses the existing metadata and guarded cleanup.
- Start / Resume reuses the saved catalogue plan, verified assets, in-flight operations and completed local stages from v0.10.0. Processing batches and stage history record the handoff.
- Statistics now indexes each preferred filename by its source tile once per coverage calculation. Automatic refresh backs off when snapshots take longer, and the live log limits its on-screen history. Full project records and exports remain available.

## 0.10.0 - 3 December 2026

- Added calendar half-year and calendar year to the zone preparation window. Automatic mode sends each ready batch to Cloud Storage and Earth Engine. Existing byte and mosaic targets still apply, and previously started batches retain their checkpoints.
- New verified local TIFFs and standard Earth Engine mosaic names carry an `_n` suffix counting inputs with at least one usable WSE/quality pair. Lite records this during the existing merge. Empty inputs remain in the per-mosaic source history, including for all-empty mosaics. Statistics exposes the measured count alongside total inputs.
- Earth Engine receives numeric `swot_valid_source_count` and `swot_source_count` properties for measured mosaics. Previously recorded asset names retain their identity on Resume. If a custom name has room only for the processing range, the count remains available in the properties.

## 0.9.1 - 2 December 2026

- New Earth Engine mosaic names show the minimum and maximum source processing versions. Standard names mark the endpoints with `MIN-` and `MAX-`, including when the values are equal. Both values are also recorded in the image properties. Local TIFFs and source manifests retain their full names.
- Automatic and manual Cloud upload plans reuse previously recorded Earth Engine names on Resume. Statistics can trace either naming convention to the original NASA inputs.

## 0.9.0 - 2 December 2026

- Lite uses **Cloud → Sign in with Google** for every project. Google returns authorization to the app through a local browser callback. Windows protects the refresh credential for the signed-in OS user. Google Cloud CLI and service-account keys are no longer sign-in options in Lite.
- Existing projects retain their catalogue, mosaics, upload journal, Statistics and cleanup receipts. A project that previously used a different identity needs a user sign-in with access to the same bucket and destination before resuming.
- A live single-date pilot verified a two-tile native mosaic from 14 catalogue-matched NASA inputs through the Storage SDK and Earth Engine. The staged generation was deleted after ingestion, the pilot prefix was empty and Resume reused the existing operation.

## 0.8.0 - 2 December 2026

- Added service account JSON authentication as the default for new Lite projects. Cloud remembers the chosen key location privately on this computer. Existing projects keep their sign-in choice, including browser sign-in and Application Default Credentials.
- New automatic TIFF transfers use Google's Python Storage client with a create-only object precondition. Durable resumable sessions, source and file checksums, Earth Engine manifests, verification, Statistics and guarded cleanup continue across upgrades.
- The Cloud setup guide covers key selection, minimum permissions, rotation and the alternatives that work without a key.

## 0.7.0 - 2 December 2026

- Added **Cloud → Sign in with Google** for workplaces without the Google Cloud CLI. The browser authorizes the Earth Engine Python client on the same computer. Existing projects continue to use their configured application credentials until browser sign-in is selected.
- Added **Check Cloud access** to check the bucket permissions and read the destination collection before submitting a mosaic.
- Browser credentials are private to the OS user and Google Cloud project. Both automatic uploads and manual imports use the existing resumable transfer, ingestion manifest, reconciliation and verified cleanup workflow.

## 0.6.0 - 28 November 2026

- Select an update in Statistics to see added dates and tiles, new preferred NASA files included in mosaics, verified EE asset IDs, and outstanding files and mosaics. Results reflect the latest retained evidence, including after retries and cleanup.
- New plans record their timestamp and predecessor. Existing plans use their archived scopes and NASA search order when available.

## 0.5.4 - 28 November 2026

- Use 3 GiB as the automatic Cloud staging cap for newly created Lite projects, including installations with no personal defaults or a partial Cloud profile. Existing project settings and explicit personal caps take precedence. The local processing batch has its own limit.

## 0.5.3 - 28 November 2026

- Show progress above the shared log during catalogue searches and processing. Stage counters use existing worker events. Overall processing progress credits complete local batches or confirmed EE coverage according to the selected route.
- Show elapsed time and a checkpoint-based estimate for the current phase. Resume credits prior work and excludes it from the estimate. Unknown-duration operations show activity until they return.

## 0.5.2 - 28 November 2026

- Add a project preference in Process to start the selected workflow after a successful catalogue plan. The default lets the user review the plan first.
- Both mosaic groupings and processing modes use the existing Resume controller and its checkpoints. An empty or failed plan or a stop requested during planning suppresses the automatic start.

## 0.5.1 - 28 November 2026

- Merge Process and Process Zones. Project owns grouping, and Process puts lossless compression and processing mode at the top. Run controls stay visible while scrolling.
- Show group order and preparation windows for zone projects. Show the overlap control in Automatic mode and the pending-batch limit when overlap is enabled. Existing preferences survive switching modes.
- Put the Cloud project ID, bucket and EE collection together in Cloud. A bucket URI or invalid bucket-like project ID gets inline guidance and blocks Cloud operations until corrected. Local-only preparation remains available.
- Use the existing project settings, saved plans, Resume controller, provenance, cleanup rules and Statistics.

## 0.5.0 - 28 November 2026

- Add an optional Automatic mode in Process: prepare the next batch while EE ingests previously submitted mosaics. Applies to exact tiles and native zone/hemisphere groups. Default remains sequential; no change to acquisition grouping, original values or overlap priorities.
- Bound unfinished ingestion batches (default 2), respect local/bucket storage limits, wait for verification at the end, and preserve uncertain/failed files. Resume polls saved task IDs before replay; worker/overlap changes do not invalidate scientific receipts.
- Show pending ingestion batches and scheduler status in Statistics; only verified source coverage counts as completed.
- Allow 1–16 Cloud transfers with independent EE-task and bucket-byte limits and one history writer. Existing transfer defaults remain unchanged. Validate positive download/extraction/mosaic worker settings.
- Add regression examples for overlap, stops, timeout, Resume, failed ingestion, metadata/history preservation, controls, and 16 concurrent transfers. No extra Cloud services are enabled.

## 0.4.2 - 27 November 2026

- Add selectable lossless ZSTD/DEFLATE encoding for newly created mosaics, shared by manual and automated processing. Preserve source values, paired quality, masks, grids and metadata; no sparse/lossy options.
- Use ZSTD for new Lite projects; preserve existing settings and share one codec between Process and Process Zones. Clarify that complete source accounting does not imply continuous spatial coverage.
- Record encoding in local provenance while keeping scientific Resume identity stable. Reuse existing verified mosaics/assets and cleaned-input evidence when only the codec changes.
- Explain oversized staging files with filename, size and selected cap; preserve files and active transfers without automatically raising the cap.
- Add exact-value GDAL, GUI persistence, ordinary/yearly Resume and cleanup regressions. Keep all investigation material outside GitHub.


## v0.4.1 — 27 November 2026

- Extend the existing zone/hemisphere workflow with a focused Process Zones tab, selected-band queue preview and optional half-month/calendar-month batch windows. Keep adaptive sizing and tile-by-tile processing as existing defaults.
- Complete each selected zone through its full date range, with hemispheres separate and adjacent in the queue. Byte/count limits may shorten windows; dates, cycles and passes remain distinct native 100 m mosaics.
- Preserve started/interrupted/completed batch IDs and checkpoints when refreshing scheduling limits. Rebatch only unstarted windows; refuse changed historical membership without replacing the saved plan.
- Add full-period zone/hemisphere Statistics and ordered batch details while retaining original tile/year/source accounting and shared Cloud/cleanup behavior.
- Clarify retained-mosaic storage pauses with retained size, configured cap and available disk space. Unuploaded mosaics remain protected.
- No new dependencies, Cloud services or routine pixel checks. Validation results are recorded in docs/lite-validation.md.

## v0.4.0 — 26 November 2026

- Add optional native UTM zone/hemisphere grouping in Project; tile-by-tile stays the default. Reuse the full engine's UTMxxN/UTMxxS naming, 100 m grids, separate UTC dates/cycles/passes and paired lowest-quality selection.
- Plan/query all contributing selected bands together before mosaicking. Keep whole-day batches, disk reserves, exact catalogue membership, guarded cleanup and durable interruption/Resume checkpoints, including switching from local preparation to automatic Cloud transfer.
- Attribute Statistics, upload filtering and source history to the actual original latitude bands, not the output hemisphere suffix. Show planned asset reduction; add grouped source-tile metadata to both Cloud routes.
- Reject silent grouping changes or additions that would alter already-started mosaics. Preserve existing plans/assets for explicit replacement review.
- Validate north/south real-GDAL fixtures against the original-source pixel oracle, interruption/resume and cleanup, plus planning, metadata, Cloud recovery and Statistics regressions. No live NASA download or Cloud/EE mutation is needed for these checks. See docs/lite-validation.md for counts and limits.

## v0.3.0 — 26 November 2026

- Restore full Statistics categories in Lite: tile/year completion, dates, processing versions, exact file histories, source lineage, mosaics, uploads, NASA searches, run/update history, storage and cleanup. Retain all table rows instead of the older preview caps.
- Add a full-period status map, completion/upload plots, search, pagination, horizontal/vertical scrolling, selected-row metadata, and full CSV/JSON export.
- Require every requested year and matching current EE evidence before marking a tile finished. Separate empty catalogue windows, pending work, stale verification and conflicting/unknown lineage. A new inventory can invalidate an old VERIFIED upload row without erasing cumulative processing history.
- Display saved NASA filename/version choices, download events and comparisons with loaded EE source lineage. Existing processing-version priority remains unchanged.
- Refresh Statistics in a separate thread, preserve workflow execution on display errors, and reject delayed results after a project/scope change. No new network requests or per-file processing checks are introduced.
- Preserve scientific processing, upload/cleanup behavior, Resume checkpoints and project schemas. The release adds information views; it does not migrate GeeUp projects or modify cloud assets.
- Validation: 842 tests passed with five existing optional/environment skips (847 total); all 17 focused Statistics checks passed after the final layout adjustment. Metadata-only replays of both retained pilot routes and desktop table/map checks passed. No live uploads or asset changes were performed.

## v0.2.0 — 26 November 2026

- Add an offline Project tile map with clickable UTM grids, zoom/pan, fit selection, country boundaries/names and tile labels.
- Combine multiple continent presets, preserving manual additions unless replacement is explicitly selected. Shared tiles are included once.
- Add whole-zone selection by northern/southern/both hemispheres; retain direct tile-name entry. All controls use the same saved project tile list.
- Keep active workflow settings frozen, preserve project history and require catalogue replanning for changed scope. Scientific processing, metadata, cleanup, Resume and Statistics contracts remain unchanged.
- Bundle public-domain Natural Earth reference boundaries with pinned source attribution; no browser, map service, extra dependency or network access is required to select tiles.
- Validation: 825 tests passed and five existing environment/opt-in skips; 16 focused map/project tests passed, with desktop visual checks of individual tiles and the combined Africa/Europe selection.

## v0.1.1 — 26 November 2026

- Support 64-bit Python 3.12, including 3.12.10, alongside Python 3.11 in the Windows setup script.
- Discover supported Python through the Windows launcher or PATH; allow an explicit `-PythonPath` and a non-mutating `-CheckOnly` check.
- Preserve existing app environments and reject incomplete or mismatched ones rather than silently rebuilding them. Check dependency consistency and app imports after installation.
- Clarify that the configured GDAL environment is independent and need not match the app's Python version. Source processing, project history, cleanup and metadata rules are unchanged.
- Validation on Python 3.12.10: clean installation, dependency/import checks, 813 passing tests and five skips, plus successful read-only NASA/Cloud/EE checks. Installer preservation checks also passed under Python 3.11.

## v0.1.0 — 26 November 2026

- Create independent SWOTFlow Lite, with Project, Process, Cloud and Statistics tabs and separate project/default files.
- Reuse the GeeUp v0.9.1 processing/verification engine, keeping native 100 m exact UTM grids, source priority, paired WSE/quality, NASA discovery/history and existing metadata contracts.
- Add catalogue-derived bounded batches with complete acquisition days, source-byte limits, free-disk reserve and prepared-mosaic backpressure.
- Support prepare-only/manual browser staging and fully automatic Cloud upload/ingestion/verification/cleanup, with separate transfer and ingestion concurrency.
- Adopt only explicit manual batch files after checksum/size/generation checks. Copy server-side into unique owned staging objects; protect unknown/replaced files and retain failures.
- Preserve Resume checkpoints, independent raw/extracted/local-mosaic/Cloud cleanup, full-plan Statistics and duplicate-acquisition detection.
- Add independent review regressions and two-route acceptance testing. Workplace browser/proxy behavior and continent-scale throughput remain environment-specific tests.
- Isolate per-user application state from GeeUp, and make all desktop launchers open Lite. Flag unknown collection lineage and cross-asset duplicate acquisitions without erasing this project's verified counts.
- Validation: 809 tests passed, five skipped; the GDAL source oracle also passed separately. Two live mosaics passed 819,200 sampled-cell checks, cleanup and Resume. See docs/lite-validation.md for scope and limitations.
