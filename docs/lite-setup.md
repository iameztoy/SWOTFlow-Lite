# SWOTFlow setup and workflow

SWOTFlow is the name of the Lite application from v0.20.0 onward. The launcher and existing project folders still use the Lite name.

[Windows setup](#first-installation) · [Mac setup](../macos/README.md) · [First project](#project-and-plan) · [Statistics and recovery](#statistics-and-recovery) · [Move a project](project-transfer.md)

## Updating the application

If a run is active, let it finish or choose **Stop after current stage** and wait for the worker to stop. Use **Check for updates… → Install → Restart Lite** when the application is idle.

Choose **Home → Open project**, select the existing data folder’s `project.yaml` and choose **Process → Start / Resume**. Projects from v0.19.2 through v0.24.0 can use their saved plans in v0.24.1. Updating the software alone does not require a new catalogue search. Keep a transferred project active on only one computer.

For versions before v0.14.0, close Lite, run the **Enable_Lite_Updates.pyz** file supplied with the release, and select the folder containing **Start_SWOTFlow_Lite.cmd**. This one-time installer enables the button and includes the new version. You can run it with the existing application's Python.

The update check uses public GitHub access. It verifies the complete source archive against the official release commit and tests the new application before switching. Updated versions are stored under your user profile. The existing Python environment is reused when its packages match. If requirements change, the installer may download packages into a separate environment. Your project folder, Statistics and checkpoints stay in place. If the new application fails at startup, the launcher reopens the previous version.

### What happens if a file fails

Automatic uploads retry temporary transfers and Earth Engine asset lookups. After repeated failures, an eligible mosaic waits for a later batch and a final recovery pass. A rejected file can go straight to the queue. A staged copy counts against the Cloud cap until it is safely released. An uncertain submission keeps its original request ID. Only a confirmed asset with matching evidence counts as verified.

In **Process**, enable **Unattended recovery** for extended NASA and Google outages and **Retry held extraction and mosaic groups once after other batches** for one additional local attempt. A failed input holds the whole affected pass. When a raster worker crashes without identifying a file, unfinished work in that window waits for Resume. Other independent windows can continue.

Use **Statistics → Project integrity → Recovery queue** to identify pending files. **Statistics → Uploads → Cloud transfers, ingestions and cleanup** shows the last failure stage, time, type and retry counts even after recovery. Denied access, storage limits and conflicting evidence may require action. Keep the project files and resume in the same project.

### How Lite handles a mosaic proof failure

A mosaic receipt binds a TIFF to its selected NASA sources, size, SHA-256 and any sidecars that affect alignment or masks. A verified Earth Engine asset can cover the group after its local copy is cleaned. When a download is incomplete, Lite checks which TIFFs remain after cleanup before planning the next upload.

During automatic processing, a missing or changed local file holds its group for recovery. Other verified groups and later batches can proceed. Check **Statistics → Project integrity → Recovery queue** for held files and **Tiles and dates → Processing batches** for details. Keep the saved plan, project folder and destination. After updating, use **Start / Resume** to recheck the original files and recorded operations. A held group stays incomplete until its evidence is valid. Review persistent discrepancies before replacing anything.

Lite reads raster values to build the mosaic. The automatic upload route checks file hashes, the Earth Engine revision, source digest, properties, times and both band grids. It does not download the Earth Engine pixels for comparison. The transfer receipt uses one pass for SHA-256 and MD5, followed by a fresh check immediately before transfer.

### Recover staging after an interrupted automatic run

In Cloud, keep **Remove verified Cloud staging copies** and **On interruption, release safely recoverable automatic uploads for local retry** selected. If processing ends with an error, Lite checks outstanding transfers and follows known EE operations up to the configured monitoring deadline. **Stop after current stage** ends the wait. Lite retains staging for ambiguous submissions and for files without a verified local copy.

Statistics → Cloud records the affected asset, release time and state. **LOCAL_RETRY** means the bucket copy is absent and the verified local mosaic is waiting for transfer. On **Start / Resume**, Lite checks EE again and applies the staging cap to any new transfer. After a power loss, open the same project and resume when connected. This safeguard works on the computer running Lite.

## First installation

On an Apple Silicon Mac, follow [Mac setup and launch](../macos/README.md) and then continue at [Project and plan](#project-and-plan). The steps below cover Windows.

Download the **Source code (zip)** from the [latest release](https://github.com/iameztoy/SWOTFlow-Lite/releases/latest) and extract it to an application folder. Keep your data project in a separate folder so it survives application updates.

The application supports **64-bit Python 3.11 and 3.12**, including **3.12.10**. Tkinter and venv must be available in that Python installation. Setup preserves an existing supported app environment. On a fresh installation it checks `py -3.12`, then `py -3.11`, then `python` on PATH. It prints the version and executable selected.

Open PowerShell in the folder containing the setup script. Run the first command once and use the second to launch SWOTFlow.

```powershell
.\Setup_SWOTFlow_Lite.ps1
.\Start_SWOTFlow_Lite.cmd
```

If several Python installations exist, or the Windows launcher does not find yours, specify your actual executable path.

```powershell
.\Setup_SWOTFlow_Lite.ps1 -PythonPath 'C:\path\to\Python312\python.exe'
```

Use `-CheckOnly` with either setup command to check without installing dependencies. Setup does not silently replace an existing `.venv` with a different interpreter. To switch interpreters, close Lite, extract the release into a fresh application folder, and run setup there; keep the external data project and its history. Do not copy `.venv` between computers. Follow your organisation's software and PowerShell execution policies.

Extraction and mosaicking use the **GDAL Python executable** you choose in **Project**. It needs GDAL with the NetCDF driver. Its Python version can differ from the version used for the interface. Setup leaves this processing environment unchanged.

For project registration, billing and a private staging bucket, follow [the Google Cloud setup guide](cloud-upload-setup.md).

### Sign in with a Google user account

1. Open your Lite data project. In **Cloud**, enter the Google Cloud project ID, bucket name and destination EE ImageCollection ID.
2. Click **Sign in with Google**. In the browser on this same computer, choose your authorized Google account and complete consent. The browser returns to a temporary localhost address. Return to Lite and wait for its confirmation. You can cancel with **Stop after current stage** in Process, or retry after the ten-minute sign-in timeout.
3. Click **Check Cloud access**. This checks the configured bucket permissions and reads the destination image collection. The check submits no ingestion. Your account still needs permission to create Earth Engine assets there.
4. Use **Start / Resume** for automatic processing, **Upload ready local mosaics** for finished local outputs, or the manual batch controls for TIFFs uploaded through Cloud Console. Reopen the same data project to resume.

Google signs you in on its own website and asks you to grant Lite access to Cloud and Earth Engine. When you approve, the browser sends a one-time authorization code to Lite on the same computer. Lite exchanges it for tokens and uses short-lived access tokens for both services. The refresh credential stays outside the data project, encrypted with Windows user protection or a macOS Keychain key. The app can renew access during long runs. To withdraw consent, use your Google Account’s third-party connections page.

Sign in on each computer that runs Lite. Existing projects keep their source history, pending task IDs, Statistics and cleanup records. If you previously used the CLI or a service account, choose a Google user with access to the same bucket and collection, then use Resume. A previously shared service-account key can be disabled or deleted in IAM if no other tool uses it.

New automatic TIFF uploads use the official Python Storage client’s `Blob.upload_from_filename()`. Lite records resumable sessions, verifies ownership, size and checksums, and removes the staged object generation after verifying the Earth Engine asset when cleanup is enabled.

Your organization must allow the Google consent page, its local callback and Python HTTPS access to Google Cloud Storage and Earth Engine. Use your organization's approved proxy and account permissions. If Google blocks consent, use the displayed Google error when contacting IT. Earth Engine receives the same metadata manifest for both upload routes.

Choose an existing empty/pilot EE ImageCollection first. The app does not automatically create collections or modify bucket retention policies. A billing alert is not a hard spending cap. US multi-region replication and other location-dependent charges may apply even when objects are deleted quickly.

Use a **new empty collection for a new Lite project**. To extend an existing collection with more tiles or dates, reopen its original project and retain its databases/logs. Use automatic and manual upload routes within that same project. Separate projects sharing one collection do not share source history: an untracked asset may contain duplicate acquisitions, so the cleanup guard retains local mosaics until that history is resolved. Do not bypass the guard or delete production assets to clear it.

## Project and plan

1. Choose **Home → New project** and select a data folder outside the application. This folder will hold the rasters, logs and project history.
2. In **Project**, choose the [tiles](#selecting-your-tiles), first and last acquisition dates and GDAL Python executable. Both dates are included. Keep **Tile by tile** or choose [zone and hemisphere grouping](#optional-native-zonehemisphere-mosaics) before the first plan.
3. For Earth Engine uploads, [configure Cloud](cloud-upload-setup.md) before planning. Use your Google Cloud project ID, the bare bucket name and the full destination ImageCollection ID. Choose a new empty collection for a new project.
4. In **Process**, choose **Mosaic compression** and the processing mode. Use **Prepare locally for manual bucket upload** to make GeoTIFFs on disk, or **Fully automatic upload and Earth Engine ingestion** to publish them as well. Choose **Project → Save settings**.
5. Choose **Process → Authenticate NASA** and enter your Earthdata Login details.
6. Choose **Catalogue / plan**. Review the preferred NASA files, expected mosaics and batches. To skip the review on a later run, select **Start / Resume automatically after a successful catalogue plan** before planning. It starts only after a successful, nonempty plan.
7. Choose **Start / Resume**. Use **Stop after current stage** to pause and wait for the worker to stop. Reopening the same project lets you resume from its saved work.

The plan records candidates from both NASA catalogues and the processing version selected for each acquisition. Run **Catalogue / plan** again when you extend the area or dates, or want to check for newer publications. Changing the worker count or cleanup settings alone does not require a new plan.

### Sign in and reconnect

The NASA sign-in normally lasts for this app session. For unattended restarts, select **Remember this NASA sign-in on this computer**. The saved copy stays outside the project, encrypted with Windows user protection or a macOS Keychain key. Set this up separately on each computer. **Forget saved NASA sign-in** removes the saved copy while allowing the active session to finish.

SWOTFlow can reconnect after a temporary outage. **Process** shows the next attempt and **Stop after current stage** ends the wait. If NASA rejects a password, use **Authenticate NASA** again. If Google rejects a saved authorization, use **Cloud → Sign in with Google**. Verified originals and existing mosaics remain available to Resume. An incomplete group waits for recovery while other complete groups can proceed.

### Reuse project settings

Use this to **start a new project** with familiar settings. To continue work with existing files and Statistics, use **Open project** or **Export for another computer** and **Import project checkpoint**.

1. Open the source project. In **Project**, choose **Export settings…** and save the JSON outside your project folder. This takes the current form values, including edits, without saving changes to the source project.
2. Choose **Project → Import settings…** and open the JSON. Choose an empty folder outside other projects, or use a newly created, unused project. A folder with a plan, recorded work or data is protected.
3. Check this computer’s GDAL Python path and the Earth Engine collection. You can edit both in the preview. Use an empty collection for a fresh run. Check whether you want automatic start after planning, then click **Import settings**.
4. Review the tiles, dates, grouping, compression, processing limits, workers, recovery, cleanup and Cloud settings. Sign in as needed and run **Catalogue / plan** when ready. Import alone starts no downloads or uploads.

The original path is a reference. SWOTFlow creates fresh download, extraction, mosaic and log paths under the new folder, with independent Statistics. The JSON includes local paths, bucket and project identifiers. Keep it private and use only trusted templates. It excludes sign-ins, data, manual upload plans, task IDs and processing history.

### Unattended recovery

Before leaving a computer running, check **Cloud → Check Cloud access** and **Process → Authenticate NASA** on that computer. If you cancelled Google sign-in, SWOTFlow keeps any previous authorization. If the check succeeds, you can resume. If access was revoked or no sign-in was saved, choose **Sign in with Google**, approve in your browser and check again. A denied bucket or collection permission needs a permissions review.

In **Process**, select **Unattended recovery** (off by default), choose **Project → Save settings** and use **Start / Resume**. You can keep your existing catalogue, preparation window, batch-ahead settings and staging limit. A temporary NASA catalogue or transfer failure gets another attempt after 1, 5, 15 and 30 minutes, then hourly. Server-requested delays and work already in progress may extend the wait. During an outage, small requests for outstanding files test whether normal transfers can resume.

During automatic processing, Lite measures how long a specific operation keeps encountering a database lock. The Process panel shows the database, operation, elapsed time and retry delay. A long download, mosaic or Earth Engine task alone cannot trigger recovery. This protection works even with Unattended recovery turned off.

After five minutes of confirmed contention, Lite reopens the waiting connection if safe. After 30 minutes it reports “Database stalled” and retries with a fresh connection each time it can safely do so. A pending commit stays on the same connection. No operation is marked complete while its evidence is missing. Lite cannot force another program to release a lock, so work requiring that database may still wait. Keep only one active project copy. Close any external database editor and leave the database and lock files in place. Stop after current stage ends the wait and keeps saved work for Resume.

With Unattended recovery enabled, temporary Earth Engine collection and inventory failures retry after 1, 5, 15 and 30 minutes, then hourly. The same schedule applies when all pending task checks are unreachable and when eligible network failures remain after other batches. Recorded retry waits do not count against the EE monitoring deadline. Individual files can wait while healthy groups continue. Interrupted transfers retain their staging evidence and uncertain imports retain the original request ID. Review permanent errors and source conflicts in Project integrity.

Independent complete groups can proceed. Affected mosaics wait for every expected source to pass verification. **Process** shows the next check in local time. **Statistics → Project integrity** lists held inputs and the batches table shows retry times in UTC. Verified files and recorded Cloud operations keep their usual Resume and cleanup checks.

For one extra local attempt, also select **Retry held extraction and mosaic groups once after other batches**. The app waits for the uploader to report late failures before choosing which groups to retry. This includes a missing TIFF discovered after the last NASA retry. If a repair still fails, its sources stay in the recovery queue.

Resume uses the saved catalogue and version choices. Each mosaic needs its complete set of selected sources. An Earth Engine submission counts as pending until the asset and its recorded sources are verified. Use a new catalogue search to look for later NASA publications.

Leave SWOTFlow open and the computer powered and connected. During automatic runs, SWOTFlow asks Windows to prevent idle sleep through Cloud and NASA waits. The display can turn off. **Stop after current stage** interrupts the wait. Closing the window during a run asks for confirmation. A reboot or sign-out still requires reopening the project and resuming it. Storage limits, rejected credentials, certificate failures and conflicts in source or asset records need attention.

The download summary counts selected sources separately from excluded versions and out-of-window matches. Sources covered by verified EE assets and sources covered by verified local mosaics have separate counts. A local mosaic still needs EE confirmation. For individual files, check **Statistics → Files and lineage → NASA inputs awaiting recovery** and the batch's `download_preview.csv`.

A scheduled retry time is the earliest next attempt. Look for **Retrying NASA** and subsequent stage results to confirm what ran. If the run ended, the saved time alone cannot restart it.

## Reading run progress

The bar above the log stays visible across tabs. During catalogue planning it counts completed grid/year searches. On Start / Resume it switches to mosaics in batches that reached the selected endpoint. For local preparation this includes prepared and EE-verified batches. For automatic processing it counts batches with confirmed EE source coverage. A submitted task can therefore remain pending after the local stage finishes. The stage line shows the active batch, grid and operation. A smaller bar appears for stages that provide a numeric counter.

Elapsed time covers the current operation. The remaining-time estimate covers the phase shown and updates at completion checkpoints. Processing needs a newly started batch to reach its endpoint before the first estimate. Previously finished batches count towards progress without contributing to the timing sample. During the first batch, after a pause, or with unknown Cloud work, elapsed time and the stage are usually the most useful indicators. Batch sizes and EE queue times can vary. Statistics provides the detailed source and verification records.

## Selecting your tiles

The map opens from Project and works offline. Click a tile to toggle it; use the wheel or Zoom buttons, right-drag to pan, and Fit selection to frame the chosen grids. Country boundaries/names and tile labels can be toggled. Labels appear as you zoom in. **Add zone** selects all available latitude-band tiles in a numbered UTM zone, with North, South or Both hemispheres. Latitude-band letters are not hemisphere suffixes: for example, UTM36S is a northern tile.

Select several continent checkboxes before adding them. Overlapping presets are deduplicated. The checkboxes choose which presets to add; the tile field/map shows the actual selection, which can then be adjusted manually. Apply selection commits map edits to the field; Cancel discards them. Save settings persists the list. Open/New resets the preset checkboxes without changing the saved tile list.

The map is a longitude/latitude reference view, covering the UTM range from 80°S to 84°N. Country boundaries are low-resolution Natural Earth references, not authoritative administrative limits. Blue indicates selected scope only. A preset includes intersecting grid cells and may include areas without NASA acquisitions. Refresh **Catalogue / plan** after changing scope. Existing project history is retained, and active workers keep their original frozen settings. Selection does not change extraction, mosaicking, metadata, cleanup or Statistics rules.

## Optional native zone/hemisphere mosaics

In **Project → Mosaic grouping**, choose **Original projection / group UTM latitude bands by hemisphere** before running Catalogue / plan. All selected latitude-band tiles in the same numbered zone and hemisphere are collected together. A group/year is processed in bounded batches; a complete UTC start-date is never split to meet a size target. Different cycles and passes stay separate. Northern and southern inputs never share an output, and different UTM zones never share an output. No resampling or reprojection is added.

For example, selected UTM36N, UTM36P and UTM36Q inputs can produce one `UTM36N` mosaic for a date/cycle/pass; UTM36L and UTM36M can produce a separate `UTM36S` mosaic. This reuses the full application's naming convention. In an **output**, N/S indicates hemisphere; in an **original source filename**, the final letter is a latitude band (source UTM36S is north of the equator). Cloud metadata records the grouping mode and original source tiles; full filenames, versions, checksums and acquisition intervals stay in project history.

Grouping uses your selected area only. To request a complete zone, select all its bands using **Select on map → Add zone → North, South or Both**. NASA catalogue checks establish which preferred inputs are available. A complete catalogue/file set does not promise gap-free satellite coverage or valid data in every pixel.

Grouped mosaics work with both transfer routes. Extraction completes for all members before mosaicking, and extracted cleanup requires complete date/pass source membership. Raw cleanup retains its verified-extraction check; local mosaic cleanup still requires confirmed EE ingestion and matching provenance. Resume reuses the same local checkpoint when switching from Prepare locally to Fully automatic. Failed or incomplete outputs are retained. Larger grouped days may exceed the storage limit: increase it explicitly or choose a smaller area before planning; the app will not silently split that day.

Statistics retains the original tile/year/source counts and shows planned mosaic count, tile-by-tile count and the difference in asset count. One grouped asset may contribute to several tiles; it is one asset, not several uploads. Each tile must still satisfy its full requested date range before it is finished.

Choose grouping before the first plan. Existing planned projects retain their mode. New dates/unrelated groups can be added with a refreshed plan, but adding a band or changed source that alters an already-started mosaic is blocked. Such a change needs a reviewed replacement in a separate project/collection; this release does not silently overwrite or rebuild earlier grouped assets. The old plan and assets are kept intact.

## Reading a mosaic filename

For example, an Earth Engine image name ending in `_MIN-PIC0-02_MAX-PGD0-01_n3` tells you two things.

- `MIN` and `MAX` give the lowest and highest processing versions among the NASA inputs. They match when all files share a version. Use `swot_processing_min` and `swot_processing_max` to filter these values in Earth Engine.
- `n3` means three source files each contained at least one usable elevation and quality pair. A valid input counts even if a better observation covers it everywhere in the overlap. In Earth Engine, `swot_valid_source_count` holds this count and `swot_source_count` includes all inputs, even empty ones.

In overlaps, SWOTFlow selects the lowest quality code and keeps the elevation from that same observation. The mosaic stays on the native 100 m UTM grid. Statistics retains the source filenames and processing versions. An older mosaic without a measured valid count shows a blank value.

## Zone processing in the Process tab

Keep **Project** as the single source of area/date selection. Combine Europe and Africa, or choose individual bands manually. Select **Original projection / group UTM latitude bands by hemisphere** in Project before the first plan. Saving a plan locks its grouping. An existing tile-by-tile project must not be switched after planning: start a separate project/collection for that change.

The **Zone processing** section appears in **Process** when the project uses zone/hemisphere grouping. The table previews the selected bands and group order. Statistics shows saved batches and verified progress. Both groupings share the same Authenticate NASA, Catalogue / plan, Start / Resume and Stop controls. Overlap is available in Fully automatic mode. Switching to local preparation keeps the overlap preference for your next automatic run.

The queue takes the first selected numbered zone, finishes the entire requested period for one selected hemisphere, finishes its other selected hemisphere if present, then moves to the next numbered zone. It gathers all selected latitude bands in a group before producing its mosaics. Northern and southern outputs remain separate; grouping does not implicitly add omitted bands or fill genuine NASA nodata.

Choose a processing window:

- **Adaptive (existing size limits)** preserves the previous batching behavior and remains the default.
- **Half-month (1–15 / 16–end)** prevents a new batch from crossing a calendar half-month boundary. The second half can contain 16 days.
- **Calendar month** prevents a new batch from crossing a month boundary.
- **Calendar half-year** uses January–June and July–December. **Calendar year** ends at 31 December. Only the selected dates are processed.

Choose **Fully automatic upload and Earth Engine ingestion** to upload each ready batch. With one-batch lookahead enabled, each verified mosaic can upload during local processing. Rebuild the catalogue plan after changing the window. Started batches keep their checkpoints.

These are maximum preparation windows, not temporal aggregation. Each UTC acquisition-start date/cycle/pass still creates its own native 100 m mosaic, with paired elevation/quality and the existing version priority. Source-byte and mosaic-count limits can produce smaller batches inside any window. A complete date is never split merely to satisfy a size target. If even one whole day exceeds the source limit or estimated disk headroom, processing pauses explicitly; no incomplete mosaic is silently accepted.

For Africa and Europe, begin with half-month windows plus the existing byte/count limits, then adjust from actual disk use. A fixed month alone cannot guarantee a small disk footprint. Catalogue planning can inspect a whole group/year without downloading those rasters; only the next processing batch is downloaded. In Prepare locally, finished mosaics accumulate until imported and verified. In automatic mode, a verified batch can be cleaned before the next batch. Do not remove unuploaded mosaics to make space.

After changing a window or batch limits, run **Catalogue / plan** to apply them to unstarted work. Existing started, interrupted and completed batch IDs, scopes and checkpoints are retained; this may leave some earlier batches larger than the newly selected window. **Start / Resume** alone uses the saved queue. New NASA membership inside an already-started window requires explicit replacement review; the old plan remains intact if that check fails.

**Statistics → Tiles and dates → Zone / hemisphere coverage** summarizes each group over the entire requested period. **Processing batches** gives queue order, dates, window, preferred inputs and expected mosaics. Original tile/year counts, full filenames, version choices, checksums and source-to-mosaic lineage remain available. Local-ready is separate from verified EE completion. One grouped mosaic is counted once, even though it represents several original tiles.

## Storage and cleanup

Open **Process → Show performance, storage and cleanup settings**. New projects start with these targets unless you have saved different defaults.

| Setting | Default | What it controls |
| --- | --- | --- |
| Mosaics per batch | 50 | Target number of outputs to prepare together |
| Source data per batch | 2 GiB | Original NASA files in a processing batch |
| Retained local mosaics | 20 GiB | When to pause preparation and make space |
| Minimum free disk reserve | 10 GiB | Space to keep free on the processing drive |
| Automatic staging cap in **Cloud** | 3 GiB | Space reserved for uploads and tracked bucket copies |

A batch keeps complete acquisition days together. An oversized day may require more space than the target. Leave room for extracted files as well as downloaded originals. The NASA network batch size controls a separate download queue.

During **Fully automatic** processing with **Clean local mosaics after verified EE ingestion and matching provenance** enabled, Lite tries to make room before a storage pause. It checks active ingestions, gives existing reservations priority and can send eligible saved local groups. If you allow batches to overlap, Lite can use a spare upload slot while a slower ingestion runs. Lite checks disk space after verified cleanup and resumes preparation once the next batch fits. This uses the saved limits on bytes and free space. The folder can still contain TIFFs.

This extra recovery pass is bounded. An unreadable TIFF can stay in **Statistics → Project integrity → Recovery queue** while other files proceed. A persistent storage pause means the next batch still cannot fit safely. Keep unverified copies, check the storage and Cloud settings, and use **Start / Resume** after resolving the limit.

- **Clean downloaded and extracted files after verified processing** allows removal of originals after verified extraction and of extracted files after verified mosaicking.
- **Clean local mosaics after verified EE ingestion and matching provenance** requires matching file and source records. Pending and failed local mosaics stay available for recovery.
- **Cloud → Remove verified Cloud staging copies** controls the temporary bucket copies separately. See [interrupted transfer recovery](#recover-staging-after-an-interrupted-automatic-run).

## Fully automatic route

Choose **Fully automatic upload and Earth Engine ingestion** in **Process**. By default, SWOTFlow prepares a local batch before uploading it. To send each verified mosaic while other groups are processing, select [Prepare one batch ahead on disk during Cloud uploads](batch-overlap.md#prepare-one-batch-ahead-on-disk).

Earth Engine can ingest a staged TIFF while other files transfer. Keep SWOTFlow open for verification and cleanup. Tasks already submitted can continue when the app is closed. Reopen the project and use **Cloud → Sync EE / clean verified copies** to check them, then **Process → Start / Resume** to continue.

Start with two Cloud transfers and two EE ingestions. You can configure 1 to 16 concurrent Cloud transfers. Transfer speed depends on your connection. The staging cap includes reservations and retained failed copies. See [worker settings](batch-overlap.md#worker-controls).

## Manual browser upload route

1. Select Prepare locally and run the local batches. Local-ready is not EE-complete. Prepared-mosaic backpressure will pause further processing before files accumulate indefinitely.
2. Cloud → Prepare manual batch. The JSON plan is saved under the project's 00_logs/manual_batches folder. It lists exact filenames, expected sizes/checksums, source folder, asset IDs and metadata. The UI prints the exact bucket folder.
3. In Cloud Console, open that bucket and exact folder; use Upload files to select only the listed TIFFs from 03_mosaics. Do not rename them. Do not overwrite prior batches. Keep the project records on the controller; TIFFs alone are insufficient to reconstruct every original processing revision.
4. Select the plan and Import / Resume bucket batch. This can run while more browser uploads arrive. Unavailable files remain waiting. Existing completed uploads are matched by bytes/checksum, not names alone.
5. Import makes a generation-checked **server-side copy** into an app-owned revision path. This avoids an overwrite of the browser source changing the bytes EE ingests. No raster is uploaded again from your computer. It temporarily creates two billed copies and a copy request; default automatic transfer avoids this extra copy.
6. EE ingestion uses the same metadata manifest as automatic upload. Only after verification are the owned copy and exact manual original generation deleted. Replaced/unlisted files are retained. Local mosaic cleanup remains separately selected and uses the same evidence as automatic mode.
7. Use Sync EE / clean verified copies to catch up, including earlier manual batches. Import status JSON files are reports, not additional batch plans.

Browser uploads cannot be constrained by the app's staging cap. Upload manageable batches and leave the controller running so objects are ingested/deleted promptly. Do not run two controllers on the same project. Moving between computers requires the project folder/history and a valid Google browser sign-in on the controller; personal resumable secrets are not part of project exports.

## Statistics and recovery

**Project integrity** compares planned sources and mosaics with the latest saved Earth Engine inventory. Review pending cleanup, duplicate source memberships and the recovery queue here. **Compare collections…** reads two Earth Engine inventories on request and compares their source lists by checksum without modifying either collection. [How to read verification results](batch-overlap.md#reading-the-verification-results)

Open **Statistics** and choose a category with the first menu and a table with the second. **Tiles and dates → Finished and pending tiles** shows each selected tile across the entire saved project period. **Entire period by tile/year** shows what remains in each year. **Status map / plots** displays the same full-period status with reference boundaries and historical upload counts.

The other categories restore detailed engine accounting: exact download/extraction filenames, source-to-mosaic lineage, processing versions, mosaic membership/exclusions, uploaded assets and pending/errors, run/update history, disk/cleanup totals, and recorded local and Cloud cleanup timestamps. A saved running checkpoint is not proof that a worker is still running. Manual original and app-owned bucket copies are listed separately. Consolidation information is read-only and only appears if this installation has a replacement register; Lite does not run consolidations.

**NASA history → All catalogue searches** includes completed and interrupted searches. Select a row and click **Load NASA search** for its filenames, selected/excluded versions and download events. The NASA-versus-EE version view compares that saved search with retained EE lineage using the existing version priority; it is not a new NASA query or a spatial-gap measurement. Refresh **Catalogue / plan** to obtain newer NASA observations.

In **Runs and updates**, choose **Update summary** and select the initial plan or a subsequent update. **Update NASA files** and **Update mosaics** keep the selected update. Tick **Pending only** to see outstanding files or mosaics. Added dates compare the two requested time ranges, including days without acquisitions. A newly added tile covers the full requested period. A newly discovered preferred filename on an earlier date is also included. Counts show each addition's latest recorded outcome. A retry or an identical catalogue refresh adds no new files. Processed means included in a mosaic with recorded source evidence. Pending means still in the current plan and awaiting verified EE coverage. Check the inventory timestamp for freshness. Historical reports use archived plans and retained catalogue order; an unavailable baseline cannot establish an update's additions.

Tables support row filtering, vertical/horizontal scrolling, pages of 200 rows and full selected-row metadata. **Export all tables** writes JSON and CSVs for all loaded tables; **Export displayed table** exports every row in that table, not just the visible page or filtered subset. NASA candidate/event/version tables refer to the selected loaded search; all original searches remain in the project database.

Statistics refreshes on opening the project/tab and periodically while a workflow is active and Statistics is visible. Refresh reads local records in a separate thread and performs no remote transfer or deletion. A read error leaves the workflow running and is displayed for retry. Large histories may take longer to read; the small retained pilot needed about 0.1 seconds per refresh, not a continent-scale performance estimate.

A complete first year never makes later years complete. Every requested yearly catalogue window must be accounted for, with all preferred sources verified against matching provenance and a current, conflict-free EE inventory. Empty completed searches are marked no available acquisitions; missing searches require a new plan. A stale inventory (older than the existing 24-hour validity period) withholds a finished tile label without erasing historical counts. Extending the scope clears the old tile completion claim until Catalogue / plan is refreshed. A newer inventory that no longer contains an asset cannot count its old VERIFIED queue row as current coverage.

Local raw/extracted/mosaic files may disappear after safe cleanup while cumulative processing counts and filenames remain in history. Disk presence, source counts, processing-stage records and mosaic asset counts are different units. The map does not certify pixel coverage or the absence of source nodata. **Cloud → Sync EE / clean verified copies** refreshes remote evidence and runs the existing guarded cleanup; it is distinct from the read-only Statistics refresh.

Project source counts remain visible if another asset in the collection has unknown lineage. Statistics reports those unresolved collection assets separately and withholds collection completeness; **Sync EE** refreshes the inventory. This does not mean the project's already verified uploads failed.

On an error, retain the project and both pending raster copies. Read the stage log or manual batch status. Retry/Resume uses stable request IDs and already completed stages. Repeated upload failure does not prove source corruption. Source changes, stale/mismatched provenance or changed object generations require review rather than blind overwrite/deletion.

Local source/metadata verification is not a guarantee of pixel-level scientific correctness across the continent. The test report documents the small sample checked. Periodic independent source/EE checks remain useful.

## Costs

Use Billing → Reports, filter to the project and Cloud Storage, group by SKU. Costs typically arrive within a day but can take longer. Disabling soft delete affects future deletions; previously deleted copies keep their prior expiry. The app tracks bytes/states, not a guaranteed final invoice. Inspect the pilot bill before terabyte-scale work.

## Lossless mosaic compression

Choose **Mosaic compression** at the top of **Process**. New projects use ZSTD; existing projects keep their saved setting (older projects without it remain uncompressed). DEFLATE is also available. All three options preserve values, quality codes, masks and native grids. The choice applies to newly created mosaics in both prepare-only and fully automatic workflows. Resume reuses already verified mosaics; it does not recompress or reupload them. See [compression details](mosaic-compression.md).
